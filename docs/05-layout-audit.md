# AITorio — аудит схем B0–B4

**Функциональные дефекты, которые не ловит текущая валидация**

Дата аудита: 2026-12-09, 16:03–16:45 MSK.
Аудит выполнен по стабильному снимку `out/B*/{layout,metrics,validation}.json`.
`src/`, `out/` и `docs/02` не изменялись; добавлен только этот файл.
Одноразовые скрипты аудита лежат вне репозитория:
`/private/var/folders/jq/3cz_308d5tl2p_slx9dl5hl00000gn/T/aitorio_audit/`.

---

## 1. Снимок

Снимок сделан 2026-12-09 16:03 MSK, до начала правок фиксера.
Работа велась только по копиям из `.../aitorio_audit/snap/`.

| Run | Файл | Размер, байт | SHA-256 (16) |
|---|---|---:|---|
| B0 | layout.json | 60 787 | `3d9de09bdb7287db` |
| B0 | metrics.json | 1 360 | `233404760a7119cb` |
| B0 | validation.json | 2 386 | `82588b2225e126c6` |
| B1 | layout.json | 588 937 | `3e77c5a8c6b46b0f` |
| B1 | metrics.json | 2 182 | `021d87955feb36ef` |
| B1 | validation.json | 33 089 | `9186a5011cc41436` |
| B2 | layout.json | 1 642 047 | `749b74ce935472df` |
| B2 | metrics.json | 3 530 | `8eb549958f691575` |
| B2 | validation.json | 66 608 | `020f3f386be3d761` |
| B3 | layout.json | 2 075 643 | `43f1c7ba43c07f8d` |
| B3 | metrics.json | 2 936 | `7ffdb6b77d1f8f01` |
| B3 | validation.json | 46 751 | `6a4fa076ba6a5380` |
| B4 | layout.json | 4 865 622 | `fdad3feacfaa9496` |
| B4 | metrics.json | 3 662 | `18446cd52cd81d4b` |
| B4 | validation.json | 102 860 | `92d0a941b6618a64` |

B0 совпадает с golden-хешем из `docs/04` (`3d9de09b…`).

**Важно:** во время аудита фиксер пересобрал живой `out/B1`:
16:14 MSK, layout 583 130 байт, SHA-256 `b018c399bfbda948…`,
validation теперь `fail` (17 errors: `stub_unfed` 12,
`underground_entry_interrupts_belt` 5). Все выводы по B1 ниже относятся
к снимку `3e77c5a8…`; точечная проверка нового B1 показывает, что
направленные разрывы (copper-plate 1/12, gear 3/12, iron 1/6,
transport-belt 0/12, 11/12 producer'ов logistic) сохраняются.
B0, B2, B3, B4 за время аудита не менялись.

---

## 2. Методика

Для каждого снимка независимо построен направленный граф:

- belt `p → p + dir(p)`;
- splitter: обе клетки 2×1/1×2, выход — `cell + dir`;
- underground: `input → output` (телепорт), вход только сзади;
- inserter: `pickup → drop` (для проверки целей, не для belt-графа);
- источники: `net.source`, все belt-роли `*_output_stub`, все
  `through_output`/`through`, producer-терминалы;
- стоки: `net.sinks` (belt-тайл или терминал), плюс producer-ветки
  проверялись отдельно («может ли каждый producer дойти хотя бы до одного
  sink»).

Дополнительно проверены: occupancy, splitter-направления, underground
interior, pipe-сети, power, bbox, sprite/shape, порт-стабы.
Механика Factorio 2.1: belt не умеет разветвляться без splitter;
встречные belt'ы (`A→B` и `B→A`) — клинч; side-load полосы — половина
пропускной; pipe-to-ground соединяется только со своей парой.

Ограничения: терминалы — виртуальные источники/стоки; side-load на splitter
и прохождение туннеля под зданием помечены как «требует проверки в игре».

---

## 3. Сводка

| Run | validation (снимок) | Недостижимых sink-портов | Producer'ов без пути к sink | Активных cross-net рёбер | Активных встречных пар | Активных dead-end belt'ов | Splitter'ов с дефектом | Сетей с side-entry > 0.5 capacity |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| B0 | pass, 0 err / 0 warn | **2** | **1** | **1** | 0 | 1 | 0 | 0 |
| B1 | pass, 0 err / 0 warn | **37** | **12** | 0 (латентно 3) | **1** | 2 | 1 (side-input) | 0 |
| B2 | fail, 9 err | **92** | **23** | **3** | **7** | 10 | **4** | 1 |
| B3 | fail, 8 err | **52** | **13** | **4** | **2** | 12 | **4** | 1 |
| B4 | fail, 17 err | **139** | **75** | **5** | **22** | 24 | **12** | 3 |
| **Σ** | | **322** | **124** | **13** | **32** | **49** | **21** | **5** |

Прочее по классам:

| Класс | B0 | B1 | B2 | B3 | B4 |
|---|---:|---:|---:|---:|---:|
| Недостижимых belt-тайлов (от источников) | 10 | 287 | 859 | 756 | 2 049 |
| `splitter_skipped_sidetap` (info) | 1 | 30 | 41 | 23 | 84 |
| `splitter_skipped_4way` (info) | 0 | 1 | 7 | 1 | 3 |
| `splitter_fallback` (info) | 0 | 0 | 5 | 1 | 27 |
| Pole на тайле belt | 0 | 0 | **9** | **4** | **8** |
| Pipe+pipe на одном тайле (2 жидкости) | — | — | **5** | **25** | **35** |
| Pipe `underground=true`, степень ≥ 2 (pass-through) | — | — | **219** | **452** | **1 200** |
| Одинаковый tier в interior двух пар | 0 | 0 | 0 | 0 | **1** |
| Bbox: `max = last_tile + 1`, `width = max − min` | да | да | да | да | да |

Вывод: **B0 (golden) и B1 (pass) содержат функциональные blocker'ы**,
которые текущая валидация не видит. B2–B4 уже падают по routing-ошибкам,
но поверх них есть отдельные классы (splitter output, встречные пары,
fluid-модель), которых в validation нет.

По severity в таблице §4: **12 blocker-классов** (F01–F10; F04 разбит на
a/b/c, F10 — известный routing collapse), **5 major** (F11–F15),
**2 minor** (F16–F17), **1 info** (F18). По runs: B0 — 2 blocker'а
(F01, F02); B1 — 5 blocker'ов (F03, F04a/b/c, F05); B2/B3/B4 — F06–F09
плюс известный F10; major-классы F11–F15 затрагивают B1–B4 в разной
степени, minor — все runs.

---

## 4. Таблица находок

Severity: **blocker** — предметы физически не текут / сущность невалидна;
**major** — потеря throughput/полосы или сомнительная buildability;
**minor** — визуал/метрика/детерминизм; **info** — модель/дыра валидации.

| ID | Sev | Run | Координаты / ID | Суть | Почему валидация не ловит | Как проверить |
|---|---|---|---|---|---|---|
| F01 | blocker | B0 | `(5,7)→(6,7)`, sink `(7,3)`, `blk:electronic-circuit:0` | iron-plate: выход подземки `ug:3:7:5:7` смотрит на восток в copper-cable belt `(6,7)`; sink `(7,3)` недостижим; штатная подача iron в EC разорвана, iron уходит в чужую ленту (возможна случайная подача через copper-инсертер — требует проверки фильтра) | `_check_net_connectivity` — union-find без направлений; `_check_mixing` — только один тайл; `exit_state=unfed` не проверяется | directed BFS от `(-3,3)`; `exit_state` у output `(5,7)` |
| F02 | blocker | B0 | `(1,-1)`, ветка `(2,-1)…(4,0)` | T-стык copper-plate оставлен belt'ом: `(1,-1)` dir 8 не может кормить восточную ветку; input-stub `(4,0)` (машина 2) не питается | `splitter_skipped_sidetap` — info; splitter не создан; sink проверяется union-find | `(1,-1)` shape=junction, splitter отсутствует; BFS |
| F03 | blocker | B1 | `(41,11)→(39,11)`, exit `(38,11)` | transport-belt: вход `ug:41:11:39:11` (known (41,11)) уводит trunk на запад; выход `(39,11)` в пустой `(38,11)`; 12/12 sink'ов y=0/y=10 недостижимы | exit `unfed` не проверяется; union-find считает trunk связанным | `exit_state` `(39,11)=unfed`; BFS от `(39,23)` |
| F04a | blocker | B1 | `(1,9)` 4-way; `(0,10)`, `(0,19)` sidetap | copper-plate: 4-way оставлен belt'ом; ветки `(0,9)`/`(2,9)` не питаются; 11/12 sink'ов, включая `(4,10)` | `splitter_skipped_4way`/`sidetap` — info; directed sink не проверяется | `(1,9)` 4 соседа, splitter нет; BFS |
| F04b | blocker | B1 | `(10,17)`, `(5,18)`, `(8,18)`, `(23,18)`… | gear: единственный splitter `splitter:net:iron-gear-wheel:10:17` имеет только side-input от output-stub `(10,16)`; 9/12 sink'ов | `_check_splitters` проверяет back/front без направления; side-input не моделируется | `dir_in=[]`, `side_in=[(10,16)]`; BFS |
| F04c | blocker | B1 | `(7,7)→(8,7)`, `(-1,3)`, `(0,4)` | iron-plate: cross-net в electronic-circuit belt; 5/6 sink'ов; боковые отводы не питаются | cross-net не проверяется; union-find | BFS; `belt:iron-plate:7:7` dir 4 |
| F05 | blocker | B1 | `(34,17)↔(35,17)`, `(37,13)→(38,13)` | logistic-science: встречная пара на row 17; main bus dead-end; 11/12 producer'ов (through outputs x=11..36) не доходят до терминала; работает только `(38,6)` | встречные пары не проверяются; union-find; `_check_mass_balance` смотрит только `net.rate` | producer→sink BFS; оба belt'а указывают друг в друга |
| F06 | blocker | B2/B3/B4 | B2 `(27,29)`, `(55,20)`; B3 `(57,25)`; B4 `(77,49)`, `(79,3)`, `(88,14)`, `(117,59)` | splitter выдаёт предмет в чужую net/пустоту: advanced→coal, plastic→sulfur, processing→coal, processing→advanced, rocket→empty, processing→empty, LDS→empty | `_check_splitters` проверяет только «есть ли belt на back/front», без net и направления; `splitter_no_output` не требует same-net | `out`-тайлы splitter'а и `net_id` |
| F07 | blocker | B1/B2/B3/B4 | B1 `(34,17)-(35,17)`; B2 7 пар; B3 2; B4 31 (22 активных) | два belt'а смотрят друг в друга: items collide, поток стоит | union-find видит ребро в обе стороны и считает связным | проверить `A→B` и `B→A` |
| F08 | blocker | B2/B3/B4 | B2 `(-2,20)`…`(-3,25)`, `(3,19)`, `(3,45)`, `(19,34)` | fluid-модель: 219/452/1200 «underground» pipe'ов используются как pass-through (степень ≥2), без `pair_id`/direction; 5/25/35 тайлов с двумя жидкостями | `_check_mixing` пропускает всё, где есть underground; geometry разрешает pipe+pipe; pipe pair не моделируется | `extra.underground`, degree, same-tile fluids |
| F09 | blocker | B4 | `(64,96)` | interior двух fast-пар одного tier: `ug:62:96:65:96` (E-W) и `rp:copper-cable:64:99:64:92` (N-S) | `_check_underground` не проверяет пересечение interior разных пар | пересечение interior-множеств |
| F10 | blocker (known) | B2/B3/B4 | 10/4/8 net'ов без sink | routing collapse: 92/52/139 недостижимых sink'ов, 23/13/75 producer'ов; известные `belt_unreachable`/`belt_disconnected` | частично ловится routing-ошибками; directed/multi-producer — нет | validation + directed BFS |
| F11 | major | B2/B3/B4 | B2 copper `(21,21)`,`(36,44)`; B3 EC; B4 `(103,94)`… | side-entry подземки = половина полосы, а net.rate близок к полной capacity: B4 copper 85/90, EC 25/30, iron 26/30; B3 EC 24.17/30; B2 copper 25/30 | `_check_capacity` сравнивает с полной capacity; side-entry только warning/info | side-entry + rate/capacity |
| F12 | major | B2/B3/B4 | B2 `(32,22)`,`(39,22)`; B3 `(16,52)`,`(23,52)`; B4 `(71,85)`,`(78,85)` | pole стоит на тайле belt (input_stub); в игре entity collision | `_check_geometry` явно разрешает pole+belt/pipe | occupancy pole+belt |
| F13 | major | B2/B3/B4 | B2 `(32,31)→pipe`, `(47,21)→pole`; B3 `(56,10)→pipe`; B4 `(74,33)→pipe`… | belt упирается в pipe/pole/пустоту и не является портом; items останавливаются | dead-end проверки нет | forward-тайл не belt/splitter/port |
| F14 | major | B1/B2/B3/B4 | B1 `(10,17)`; B2 3; B3 3; B4 9 | splitter без directed front-input; feed только сбоку или отсутствует | `splitter_no_input` — undirected back-adjacency | `dir_in=[]` при `side_in≠[]` |
| F15 | major | B2/B3/B4 | heavy/light/petroleum | pipe-net объявлен одним, но физически 5/5/7, 12/12/14, 20/20/20 компонент; `Net.source` — только первый producer | pipe-connectivity/source-sink не проверяются | 4-neigh components по `net.tiles` |
| F16 | minor | все | B0 `(-3,1)`,`(-3,3)` вне bbox | `_bbox_of` использует `x+width` и `max−min`: bbox 24×10/240 вместо 25×11/275; терминалы не входят в bbox | bbox-инварианта нет | сравнить min/max с тайлами |
| F17 | minor | B1–B4 | splitter render | в `render.py` belt-спрайт растягивается на 2×2 и вставляется в каждую клетку splitter'а; для 2×1 получается наложение 2×2 | render-инвариантов нет | визуально/по коду |
| F18 | info | B4 | `(61,36)`, `(55,60)` | port.direction=E, stub-belt direction=N; возможно допустимый ранний поворот, но контракт порта нарушен | нет проверки port direction vs stub | сравнить port/stub |

---

## 5. Разбор ключевых находок

### 5.1. B0 (golden): iron-plate не доходит до electronic-circuit

Цепочка iron-plate:

```
terminal supplied iron (-3,3)
  → (-2,3) → (-1,3) → (-1,4) → (-1,5) → (0,5) → (0,6)
  → (0,7) underground input (side, half throughput)
  → pair ug:0:7:2:7 → (2,7)
  → (3,7) underground input → pair ug:3:7:5:7 → (5,7) output
  → forward (6,7): belt:copper-cable:6:7  ← чужая net
```

`(5,7)` имеет `exit_state="unfed"`; sink `(7,3)` (input-stub
`blk:electronic-circuit:0:in_belt_0`) недостижим. При этом iron-plate
физически доезжает до `(5,7)` и сворачивает на copper-cable ленту `(6,7)`
(dir 0, north). Это одновременно:

- разрыв штатной подачи: input-stub `(7,3)` не получает iron, inserter
  `blk:electronic-circuit:0:in_ins_0` стоит без предмета;
- contamination: iron-plate едет по copper-cable net к `(10,0)`.

Оговорка: обычный inserter не фильтрует предметы, поэтому часть iron может
случайно попасть в EC через copper-инсертер `(10,1)`. Но это не штатный
маршрут, и он не отменяет разрыв `(5,7)→(7,3)`. Кроме того, канал
copper-cable у EC ограничен одним basic-инсертером (0.84/с против 3/с,
см. §6.5), поэтому фактическая ставка EC в любом случае далека от 1/с.

Валидация B0 — `pass`; единственные info: `splitter_skipped_sidetap` и
`underground_side_entry`.

### 5.2. B0 (golden): второй input меди не питается

`net:copper-plate`:

```
terminal supplied copper (-3,1) … (-2,-1) → (-1,-1) → (0,-1) → (1,-1) [junction, dir 8]
                                                      ├─ (1,0)  input_stub машины 1  ✅
                                                      └─ (2,-1)…(4,-1) → (4,0) input_stub машины 2  ❌
```

У `(1,-1)` три same-net соседа: `(0,-1)` (вход), `(1,0)` (sink) и `(2,-1)`
(ветка). Belt dir 8 не может одновременно идти на юг и на восток; splitter
не поставлен, потому что `place_splitters` классифицировал это как
`side-tap` и оставил info. Ветка `(2,-1),(3,-1),(4,-1),(4,0)` не имеет
ни одного входа.

`blk:copper-cable:0` — 2 машины; машина 2 (`(3,2)`, input-stub `(4,0)`)
стоит. Оценка блока 4 cable/s недостижима даже без учёта inserter'ов.

### 5.3. B1: transport-belt — 0 из 12

`net:transport-belt`, source `(39,23)`:

```
(39,23) → (40,23) → (41,23) → … north … (41,12)
  → (41,11) underground input (dir W, side; known «вход в разрыве»)
  → pair ug:41:11:39:11 → (39,11) output
  → forward (38,11): пусто → dead end
```

`(41,11)` — тот самый known input из списка «5 входов». Он стоит на trunk'е:
вместо продолжения на север (там `(41,10)` — другой underground input)
trunk уходит на запад и обрывается. Все 12 sink'ов на y=0/y=10 недостижимы,
`validation=pass` (union-find).

### 5.4. B1: copper-plate/gear/iron — боковые отводы без splitter'ов

- copper-plate: 4-way `(1,9)` + `side-tap` `(0,10)`, `(0,19)`; 1/12 sink'ов.
  Главный путь доходит только до `(1,10)` (input copper-cable), ветки
  `(0,9)`/`(2,9)` не питаются; `(4,10)` (второй input copper-cable) — bad.
- gear: `splitter:net:iron-gear-wheel:10:17` (dir E) не имеет front-входа:
  feed от output-stub `(10,16)` идёт с севера в бок splitter'а. 3/12 sink'ов.
  Остальные ветки — `sidetap` info: `(5,18)`, `(8,18)`, `(11,17)`, `(13,17)`,
  `(14,17)`, `(16,17)`, `(17,18)`, `(20,18)`, `(23,18)`, `(26,18)`.
- iron: cross-net `(7,7)→(8,7)` в electronic-circuit; 1/6 sink'ов;
  side-taps `(-1,3)`, `(0,4)`, `(10,8)`, `(13,8)`, `(16,8)`, `(23,16)`,
  `(24,17)`.

Все эти warning'и имеют severity `info`; ни один не приводит к error.

### 5.5. B1: logistic-science — 11 из 12 producer'ов не доходят до терминала

`net:logistic-science-pack` имеет 10 through-output'ов на row 6 и 2
output-stub'а на row 16.

- row 17: `(32,17)E (33,17)E (34,17)E` и `(35,17)W (36,17)E (37,17)N`.
  Пара `(34,17)↔(35,17)` — встречная: items collide. Output-stub'ы
  `(32,16)` и `(35,16)` не могут слиться; row 17 разорван.
- row 6: main bus идёт до `(37,6)`, поворачивает на юг и умирает в
  `(37,13)→(38,13)` (пусто). Терминал `(43,5)` питается только через
  `(38,6)` (through output) → `(39,6)` → `(39,5)` tunnel → `(41,5)` →
  `(42,5)` → терминал.

Итог: 11/12 producer'ов не имеют пути ни к одному sink. `validation=pass`;
`sink` формально достижим (от seeding `(38,6)`), поэтому net-level проверка
его не видит. Это важный класс: **несколько producer'ов на одну net**.

### 5.6. B2/B3/B4: splitter выдаёт в чужую net/пустоту

Активные примеры (клетки splitter'а и выходы):

| Run | Splitter | dir | Выходы | Проблема |
|---|---|---:|---|---|
| B2 | `splitter:net:advanced-circuit:27:29` | W | `(26,29)` → coal; `(26,30)` → OK | mix advanced→coal |
| B2 | `splitter:net:plastic-bar:55:20` | E | `(56,20)` OK; `(56,21)` → sulfur | mix plastic→sulfur |
| B3 | `splitter:net:processing-unit:57:25` | N | `(57,24)` → coal; `(58,24)` OK | mix processing→coal |
| B4 | `splitter:net:processing-unit:77:49` | N | `(77,48)` → advanced; `(78,48)` OK | mix processing→advanced |
| B4 | `splitter:net:rocket-fuel:79:3` | E | `(80,3)` пусто; `(80,4)` OK | потеря полосы |
| B4 | `splitter:net:electronic-circuit:88:14` | E | `(89,14)` OK; `(89,15)` пусто | потеря полосы |
| B4 | `splitter:net:low-density-structure:117:59` | N | `(117,58)` пусто; `(118,58)` OK | потеря полосы |

`_check_splitters` проверяет `input_ok`/`output_ok` как «есть belt на
back/front», без `net_id`, направления и same-net. Поэтому все эти
splitter'ы проходят (кроме одного `splitter_no_input` в B4, который
случайно не имеет belt на back).

### 5.7. Встречные belt'ы

Полный список активных встречных пар (обе клетки достижимы):

- B1: `(34,17)-(35,17)` — 1.
- B2: 7 пар: `(29,30)-(30,30)`, `(32,30)-(33,30)`, `(35,29)-(36,29)`,
  `(38,29)-(39,29)`, `(41,29)-(42,29)`, `(-6,4)-(-5,4)`,
  `(51,38)-(52,38)`.
- B3: `(55,34)-(55,35)`, `(57,12)-(57,13)`.
- B4: 31 пара, 22 активных; например `(71,92)-(72,92)`,
  `(74,92)-(75,92)`, … — вся row 92 advanced-circuit собрана из
  чередующихся E/W-сегментов.

Union-find считает такие пары связными (ребро в обе стороны), поэтому
`belt_disconnected`/`belt_unreachable` их не видят.

### 5.8. Fluid-модель B2–B4

1. **Pass-through underground pipe.** У pipe нет `pair_id` и направления.
   `extra.underground=true` ставится на тайл, который продолжает
   surface-путь. Пример B2: `(-3,20)`, `(-3,21)`, …, `(-3,25)` — цепочка
   `underground` pipe'ов, каждый имеет ≥2 same-fluid соседа. Реальный
   pipe-to-ground так не соединяется: он соединяется только со своей парой.
   Таких pipe'ов: B2 — 219, B3 — 452, B4 — 1200.
2. **Две жидкости на одном тайле.** B2 `(-2,20)`, `(-2,32)`, `(3,19)`,
   `(3,45)`, `(19,34)`; B3 25 тайлов; B4 35. Оба pipe'а помечены
   `underground`, `_check_mixing` такой тайл пропускает. Две
   pipe-to-ground сущности на одном тайле невалидны.
3. **Рендер** рисует pipe как плоский цветной прямоугольник и игнорирует
   `underground`; на картинке видны соседние/пересекающиеся разные жидкости.
4. **Net-компоненты.** `net.tiles` одного fluid-net распадается на
   5/5/7 (B2), 12/12/14 (B3), 20/20/20 (B4) компонент. Проверка показала,
   что у каждого sink есть producer в его компоненте, то есть это не
   starvation, но `Net.source`/`deficit`/max-flow описывают не одну сеть.

### 5.9. B4: пересечение туннелей одного tier

`ug:62:96:65:96` (fast, E-W) и `rp:copper-cable:64:99:64:92` (fast, N-S)
имеют общий interior-тайл `(64,96)`. `docs/04` явно фиксирует правило
«interior общий, два туннеля не могут делить один тайл». Валидация
`_check_underground` проверяет только surface-belt на intermediate-тайлах
одной пары, но не пересечение interior двух пар.

---

## 6. Подтверждено известное

Эти классы уже были известны; здесь — подтверждение на снимке и уточнения.

1. **5 входов подземки в разрыве другой ленты.**
   В B1 присутствуют `(39,9)`, `(40,-1)`, `(29,18)`, `(37,8)`, `(41,11)`.
   У `(41,11)` `entry_state="side"`; у остальных — `front`.
   Дополнительно: `(41,11)` не просто «в разрыве», а уводит trunk
   transport-belt на запад и обрывает его (F03).
2. **4 выхода подземки `exit_state=side`.**
   B1: `(-2,4)`, `(11,-1)`, `(41,9)`, `(9,8)`. Подтверждено.
   В B2/B3/B4 таких выходов уже 14/20/21; это отдельный новый масштаб.
3. **22 input_stub не питаются.**
   В снимке B1 недостижимы 37 sink-портов. Из известного списка
   подтверждаются copper-plate y=20 (10 портов) и gear y=20 (8 портов);
   inserter-стабы `(13..37,0)` и `(31/34,10)` в этом снимке, наоборот,
   достижимы (known-список частично устарел). Новые недостижимые:
   copper-plate `(4,10)`, iron-plate 5 портов, transport-belt 12 портов.
4. **`_check_net_connectivity` — union-find без направлений.**
   Подтверждено: B0 iron/copper-plate, B1 transport-belt/copper-plate/gear/
   iron/logistic проходят проверку, хотя направленных путей к sink нет.
   Это корневая причина F01–F05 и F07.
5. **Inserter throughput не учитывается.**
   Это известно и зафиксировано в `docs/03` (D5/D6): B0 legacy намеренно
   отключает throughput-проверки, B0 7/7 портов > 0.84/с; B1 20/86;
   B2 20/133. Аудит подтверждает цифры (например, B0 EC copper-cable:
   0.84/с против 3/с = 28% рейтинга; B0 copper-cable output 1.68/с против
   4/с = 42%), но **не считает это новой находкой** — это документированное
   ограничение текущей модели.
6. **B2–B4 routing errors.** `belt_unreachable`/`belt_disconnected`/
   `splitter_no_input` известны и перечислены в `docs/04` §0.3.
   Аудит не переоткрывает их, а показывает, что поверх них есть
   cross-net/head-on/splitter/fluid-дефекты (F06–F09).

---

## 7. Дыры валидации

Приоритет P0 — пропускает blocker'ы прямо сейчас.

### P0

1. **Directed reachability net'а.** Нет проверки «source/producer → sink»
   по направленным рёбрам. `_check_net_connectivity` — union-find.
   Примеры: B0 F01/F02, B1 F03–F05, все B2–B4.
   Нужно: directed BFS + отдельно «каждый producer → хотя бы один sink»,
   «каждый sink ← хотя бы один producer».
2. **Встречные пары belt'ов.** `A→B` и `B→A` считаются связностью.
   Пример: B1 `(34,17)-(35,17)`, B2 7, B3 2, B4 31.
3. **Splitter: направление входа/выхода и net.** `_check_splitters`
   проверяет только наличие belt на back/front. Нет проверки, что вход
   направлен в splitter, а выход идёт в same-net belt.
   Примеры: B2 `(27,29)`, `(55,20)`; B3 `(57,25)`; B4 `(77,49)`,
   `(79,3)`, `(88,14)`, `(117,59)`.
4. **Underground exit target/state.** `exit_state` пишется routing'ом, но
   validation его не проверяет. Пример: B0 `(5,7)` → пусто/чужая net;
   B2 13 активных, B4 17 активных.
5. **Cross-net belt output.** Belt, чей forward-тайл — belt/splitter
   другой net, не ловится. Пример: B0 `(5,7)→(6,7)`; B2 3 активных,
   B3 4, B4 5.
6. **Lane-level capacity.** `_check_capacity` сравнивает `net.rate` с
   полной `capacity`, но side-entry даёт половину полосы.
   Примеры: B4 copper 85/90 (7 side-entry), EC 25/30 (26), iron 26/30;
   B3 EC 24.17/30; B2 copper 25/30.
7. **Multi-producer nets.** `Net.source` — один, а producer'ов может быть
   10–12. `_check_mass_balance` смотрит только `net.rate`.
   Пример: B1 logistic 11/12 producer'ов dead-end.

### P1

8. **Pipe-to-ground pairing/direction.** У pipe нет пары; «underground»
   используется как выключатель mixing. Нужны `pair_id`, direction,
   interior и проверка same-fluid pass-through.
9. **Pipe-net connectivity/source-sink.** Нет аналога
   `_check_net_connectivity` для `netfluid:*`; `net.tiles` может быть
   несколькими компонентами.
10. **Same-tier tunnel interior.** Нет проверки пересечения interior двух
    пар; пример B4 `(64,96)`.
11. **Pole collision.** `_check_geometry` разрешает pole+belt/pipe.
    Примеры: B2 9, B3 4, B4 8.
12. **Bbox-инвариант.** `_bbox_of` использует `x+width` и `max−min`;
    bbox не matches min/max тайлов; B0 терминалы `(-3,1)`,`(-3,3)` вне bbox.
13. **Inserter exact target.** `_check_inserter_reach` ищет любой belt/
    machine в радиусе, а не точные `pickup`/`drop`; не проверяет, что
    drop input-инсертера — машина того же блока, а pickup output — машина
    с нужным продуктом. В текущем снимке геометрия инсертеров чистая, но
    проверка слабая.
14. **Terminal reachability.** Нет проверки, что consumer-терминал имеет
    входящий belt/pipe, а producer — исходящий. Пример B2: терминалы
    `(59,11)`, `(59,13)` без feed (следствие routing-ошибок).

### P2

15. **Render invariants.** Нет проверки `shape`/`sprite_row` (сейчас
    совпадают с алгоритмом), sprite splitter'а, start/end caps, bbox,
    иконок.
16. **Port direction vs stub.** B4 `(61,36)`, `(55,60)`: port E, stub N.
17. **Wire length ≤ wire_reach.** `_check_power` строит граф по
    `layout.wires`, но не проверяет длину; в текущих данных нарушений нет.
18. **Pipe on belt/machine/pole.** Geometry частично ловит; pipe на
    terminal ловится, pipe на pole — нет.

---

## 8. Что проверить в игре

Эти пункты влияют на severity; часть механики в модели спорная.

1. **Pole на тайле belt.** Скорее всего нельзя (entity collision).
   Проверить B2 `(32,22)`, B3 `(16,52)`, B4 `(71,85)`.
2. **Side-input в splitter.** B1 `splitter:net:iron-gear-wheel:10:17`:
   feed от output-stub `(10,16)` приходит с севера в бок E-flow splitter'а.
   Если side-load на splitter допустим — splitter работает как merge;
   если нет — весь gear-блок без входа.
3. **Underground belt под pole.** B4 interior `(118,72)` и `(85,70)`:
   допустимо ли проводить туннель под столбом.
4. **Pipe-to-ground pass-through.** Точно ли нельзя соединять
   pipe-to-ground «цепочкой» (B2 `(-3,20)…(-3,25)`); в модели это
   обычные pipe-узлы.
5. **Inserter throughput.** 0.84 items/s для basic, 2.4 для fast;
   bulk/stack с stack size не моделируются. Это known `docs/03`.
6. **Side-load half-lane.** Считать ли side-entry строго половиной
   полосы; от этого зависит F11.
7. **Head-on belt.** Подтвердить, что два belt'а лицом к лицу не
   передают предметы (в игре — collision/backpressure).

---

## 9. Топ-10 по важности

| # | ID | Sev | Run | Координаты | Что делать (класс фикса, без кода) |
|---:|---|---|---|---|---|
| 1 | F01 | blocker | B0 | `(5,7)→(6,7)`, sink `(7,3)` | Запретить underground-output в чужую net; directed-проверка exit→same-net; перестроить iron-маршрут |
| 2 | F02 | blocker | B0 | `(1,-1)`, ветка `(2,-1)…(4,0)` | Любой split (1 вход, ≥2 выхода) обязан быть splitter'ом; `side-tap` не понижать до belt |
| 3 | F03 | blocker | B1 | `(41,11)→(39,11)→(38,11)` | Не ставить tunnel-input на trunk без продолжения exit'а; проверять exit target |
| 4 | F04a/b/c | blocker | B1 | `(1,9)`, `(10,17)`, `(7,7)→(8,7)` | 4-way и sidetap — только splitter; splitter orientation/feed; cross-net запрет |
| 5 | F05 | blocker | B1 | `(34,17)↔(35,17)`, `(37,13)→(38,13)` | Встречные пары и dead-end шины; multi-producer reachability |
| 6 | F06 | blocker | B2/B3/B4 | `(27,29)`, `(55,20)`, `(57,25)`, `(77,49)`, `(79,3)`, `(88,14)`, `(117,59)` | Splitter output должен идти в same-net belt; запретить empty/foreign/pipe |
| 7 | F07 | blocker | B1/B2/B3/B4 | B1 1, B2 7, B3 2, B4 31 (22 активных) | Ввести проверку head-on; routing не должен строить встречные сегменты |
| 8 | F08 | blocker | B2/B3/B4 | B2 `(-2,20)…`; B3 25 тайлов; B4 35 | Модель pipe-to-ground: pair_id/direction/interior; запретить два fluid на тайле |
| 9 | F11 | major | B2/B3/B4 | B4 copper 85/90, EC 25/30, iron 26/30 | Lane-level capacity с derate side-entry; выбирать более быстрый belt/несколько полос |
| 10 | F12 | major | B2/B3/B4 | B2 9, B3 4, B4 8 | Сделать pole hard-occupancy для belt (кроме явно разрешённых случаев) |
| — | F09 | blocker | B4 | `(64,96)` | Следующий по важности: запрет same-tier interior |
| — | F13 | major | B1–B4 | B1 2, B2 10, B3 12, B4 24 | Dead-end detector; terminal/stub-only исключения |

---

## 10. Приложение: достижимость по net'ам B0/B1

Обозначения: `tiles` — тайлов в net; `reach` — достижимо от источников;
`sinks` — достижимо sink-портов.

### B0

| net | tiles | reach | sinks | вердикт |
|---|---:|---:|---|---|
| copper-cable | 21 | 21 | 1/1 | OK (2 producer'а сливаются side-load'ом) |
| copper-plate | 11 | 7 | 1/2 | `(4,0)` не питается (F02) |
| electronic-circuit | 4 | 4 | 1/1 | OK по графу; iron приходит с чужой net (F01) |
| iron-plate | 16 | 10 | 0/1 | sink `(7,3)` недостижим, cross-net (F01) |

### B1 (снимок `3e77c5a8…`)

| net | tiles | reach | sinks | producer'ы | вердикт |
|---|---:|---:|---|---|---|
| automation-science-pack | 66 | 66 | 1/1 | 11/11 | OK |
| copper-cable | 69 | 28 | 1/1 | все | 41 тайл dead-ветки |
| copper-plate | 57 | 12 | 1/12 | source | 4-way/sidetap (F04a) |
| electronic-circuit | 23 | 23 | 1/1 | все | OK |
| inserter | 64 | 53 | 12/12 | все | OK, 11 тайлов dead |
| iron-gear-wheel | 77 | 18 | 3/12 | все (при валидном side-input) | splitter side-input + sidetaps (F04b) |
| iron-plate | 60 | 3 | 1/6 | source | cross-net + sidetaps (F04c) |
| logistic-science-pack | 49 | 44 | 1/1 | **1/12** | head-on + dead-end (F05) |
| transport-belt | 85 | 16 | **0/12** | **0/1** | tunnel exit dead (F03) |

---

## 11. Воспроизведение

Снимок и скрипты:

```bash
cd /private/var/folders/jq/3cz_308d5tl2p_slx9dl5hl00000gn/T/aitorio_audit
python3 audit_calc.py          # сводка findings.json
python3 analyze2.py B0         # directed reachability B0
python3 cross_dead.py          # cross-net/dead B0..B4
python3 split_check.py         # splitter direction/output
python3 ug_check.py            # underground exits/interiors
python3 fluids2.py             # pipe nets
python3 inserter_check.py      # exact inserter endpoints
python3 render_check.py        # shape/sprite_row
```

Точечно:

```bash
cd /Users/aleksandrskvorcov/Documents/Projects/Personal/AITorio
jq '.entities[] | select(.x==5 and .y==7)' out/B0/layout.json
jq '.entities[] | select(.x==1 and .y==-1)' out/B0/layout.json
jq '.entities[] | select(.extra.pair_id=="ug:41:11:39:11")' out/B1/layout.json
jq '.entities[] | select(.kind=="splitter")' out/B2/layout.json
```

**Итог:** golden B0 проходит `validate`, но содержит два направленных
разрыва: штатная подача iron в electronic-circuit разорвана и iron уходит
в copper-cable net (F01), а второй input меди не питается (F02). B1
проходит `validate`, но 37 sink-портов и 12 producer'ов не имеют
направленного пути. Основной класс фикса — не «добавить ещё один warning», а ввести
направленную модель потока (net + producer→sink), запретить split без
splitter'а и встречные пары, проверять splitter/underground exit по
направлению и net, и заменить фиктивные pipe-to-ground на пары.
