"""Russian UI strings and translations for warnings/issues (display only)."""
from __future__ import annotations

from typing import Any

LAYERS = {
    "belts": "Конвейеры",
    "pipes": "Трубы",
    "machines": "Машины",
    "inserters": "Манипуляторы",
    "poles": "ЛЭП",
    "wires": "Провода",
    "terminals": "Терминалы",
    "icons": "Иконки",
}

METRICS = {
    "area_bbox": "Площадь (габарит)",
    "area_used": "Площадь (занято)",
    "machines": "Машины",
    "inserters": "Манипуляторы",
    "belt_tiles": "Конвейеры",
    "pipe_tiles": "Трубы",
    "poles": "Столбы",
    "transport_cost": "Транспортная стоимость",
    "energy_total": "Энергия",
    "power_coverage": "Покрытие ЛЭП",
}

KINDS = {
    "machine": "машина",
    "inserter": "манипулятор",
    "belt": "конвейер",
    "splitter": "разделитель",
    "pipe": "труба",
    "pole": "столб ЛЭП",
    "terminal": "терминал",
    "other": "объект",
}

ROLES = {"input": "вход", "output": "выход", "through_output": "выход на транзит"}
SEVERITY = {"error": "ошибка", "warning": "предупреждение", "info": "информация"}
CATEGORY_RU = {
    "crafting": "Сборка",
    "advanced-crafting": "Продвинутая сборка",
    "crafting-with-fluid": "Сборка с жидкостью",
    "smelting": "Плавка",
    "chemistry": "Химия",
    "oil-processing": "Переработка нефти",
    "centrifuging": "Центрифугирование",
    "rocket-building": "Ракетостроение",
    "metallurgy": "Металлургия",
}

WARNING_LABELS = {
    "rounding_surplus": "Излишек от округления",
    "byproduct_surplus": "Побочный продукт",
    "surplus_backpressure": "Излишек заполнит конвейер",
    "parallel_belt_lines": "Параллельные конвейеры",
    "belt_unreachable": "Недостижимый конвейер",
    "belt_deficit": "Дефицит конвейерной сети",
    "belt_capacity": "Перегрузка конвейера",
    "underground_overflow": "Нет пары подземного конвейера",
    "underground_pair": "Некорректная пара подземного конвейера",
    "underground_pair_dropped": "Пара подземного конвейера разорвана",
    "underground_distance": "Слишком длинный подземный конвейер",
    "underground_direction_vector": "Направление подземной пары не совпадает с вектором вход→выход",
    "underground_role_reversed": "Вход и выход подземки стоят не на тех стабах",
    "underground_sink_bus": "Подземка соединяет два потребителя (шина)",
    "splitter_fallback": "Разделитель не размещён",
    "splitter_skipped_4way": "Перекрёсток 4-way без разделителя",
    "splitter_skipped_sideload": "Слияние на боковой вход без разделителя",
    "splitter_skipped_sidetap": "Боковой отвод без разделителя",
    "splitter_isolated": "Разделитель без конвейера",
    "splitter_no_input": "Нет конвейера на входе разделителя",
    "splitter_no_output": "Нет конвейера на выходе разделителя",
    "fluid_deficit": "Дефицит жидкости",
    "fluid_deficit_small": "Небольшой дефицит жидкости",
    "fluid_mixing": "Смешивание жидкостей",
    "belt_mixing": "Смешивание предметов",
    "lane_mixing": "Смешивание предметов на дорожке",
    "belt_cross_item_merge": "Слияние разных предметов на соседних лентах",
    "side_load_without_upstream": "Боковая подача в конвейер без продолжения сзади",
    "overlap": "Пересечение объектов",
    "non_integer": "Нецелые координаты",
    "power_no_poles": "Нет столбов ЛЭП",
    "power_uncovered": "Непокрытый потребитель",
    "power_disconnected": "Сеть ЛЭП не связна",
    "inserter_no_belt": "Манипулятор не достаёт до конвейера",
    "inserter_no_machine": "Манипулятор не достаёт до машины",
    "inserter_output_no_belt": "Нет конвейера под выходом манипулятора",
    "inserter_belt_target": "Нет конвейера под входом манипулятора",
    "mass_balance": "Нарушен баланс потоков",
    "net_missing": "Нет сети для предмета",
    "cross_machines": "Машины не совпадают с планом",
    "cross_terminal": "Терминал не связан с сетью",
    "unknown_prototype": "Неизвестный прототип",
    "belt_disconnected": "Сеть конвейера разорвана",
    "entity_on_terminal": "Объект стоит на терминале",
    "through_output": "Выход на транзитный конвейер",
    "through_output_fallback": "Выход оставлен на стабе",
    "through_output_rate_exceeded": "Транзитный конвейер перегружен для бокового входа",
    "through_output_no_belt": "Нет конвейера под транзитным выходом",
    "through_output_item_mix": "Под транзитным выходом чужой предмет",
    "through_output_wrong_direction": "Транзитный конвейер смотрит не вдоль ряда",
}


def display_name(display: dict[str, str] | None, kind: str, name: str | None) -> str:
    if not name:
        return ""
    if display:
        return (display.get(f"{kind}:{name}") or display.get(f"item:{name}")
                or display.get(f"fluid:{name}") or name)
    return name


def warning_message_ru(w: dict[str, Any], display: dict[str, str] | None = None) -> str:
    code = w.get("code", "")
    item = w.get("item") or w.get("fluid") or ""
    item_name = display_name(display, "item", item)
    if code in ("rounding_surplus", "byproduct_surplus"):
        rate = w.get("rate", 0)
        mode = w.get("mode", "")
        if code == "rounding_surplus" and mode == "backpressure":
            return f"Излишек {rate:.3g}/с «{item_name}» заполнит конвейер"
        if code == "byproduct_surplus" and mode == "backpressure":
            return f"Побочный продукт «{item_name}»: излишек {rate:.3g}/с заполнит конвейер"
        if code == "rounding_surplus":
            return f"Излишек {rate:.3g}/с «{item_name}» (округление)"
        return f"Побочный продукт «{item_name}»: излишек {rate:.3g}/с (абстрактный сток)"
    if code == "surplus_backpressure":
        return f"Излишек «{item_name}» ({w.get('rate', 0):.3g}/с) заполнит конвейер"
    if code == "parallel_belt_lines":
        return f"Сеть «{item_name}»: {w.get('lines', '?')} параллельных конвейеров для {w.get('rate', 0):.1f}/с"
    if code == "belt_unreachable":
        return f"Сеть «{item_name}»: не удалось подключить {w.get('unreachable', '?')} терминал(ов)"
    if code == "belt_deficit":
        return f"Сеть «{item_name}»: дефицит {w.get('deficit', 0):.3g}/с"
    if code in ("fluid_deficit", "fluid_deficit_small"):
        return f"Трубная сеть «{item_name}»: дефицит {w.get('deficit', 0):.3g}/с"
    if code == "underground_overflow":
        return (f"Сеть «{item_name}»: {w.get('tiles', '?')} тайл(ов) пересечения "
                f"без допустимой пары подземного конвейера")
    if code == "underground_pair_dropped":
        return "Пара подземного конвейера разорвана; оставлен обычный конвейер"
    if code == "splitter_fallback":
        return f"Стык {w.get('tile', '')} оставлен обычным конвейером (нет места для разделителя)"
    if code == "through_output":
        return (f"«{item_name}»: {w.get('ports', '?')} выход(ов) на транзитном "
                f"конвейере в ряду y={w.get('row_y', '?')}")
    if code == "through_output_fallback":
        return (f"«{item_name}»: выход оставлен на стабе в ряду y={w.get('row_y', '?')} "
                f"({w.get('reason', '')})")
    if code == "through_output_rate_exceeded":
        return (f"«{item_name}»: транзитный конвейер {w.get('rate', 0):.1f}/с не "
                f"вмещает боковой вход, выход оставлен на стабе")
    label = WARNING_LABELS.get(code, "Предупреждение")
    if item_name:
        return f"{label}: «{item_name}»"
    return f"{label}: {w.get('message', '')}"


def issue_message_ru(code: str, message: str, tile: Any = None, entity_ids: Any = None) -> str:
    tile_txt = f" {tile}" if tile else ""
    ids = list(entity_ids or [])
    if code == "overlap":
        return f"Пересечение объектов в тайле{tile_txt}" + (f" ({len(ids)} объектов)" if ids else "")
    if code == "non_integer":
        return "Нецелые координаты объекта"
    if code == "belt_capacity":
        return "Поток сети превышает ёмкость конвейера"
    if code == "fluid_deficit":
        return "Дефицит пропускной способности труб"
    if code == "fluid_deficit_small":
        return "Небольшой дефицит жидкости"
    if code == "fluid_mixing":
        return "Смешивание жидкостей в трубной сети"
    if code == "belt_mixing":
        return "На одном тайле конвейера несколько предметов"
    if code == "lane_mixing":
        return "Смешивание разных предметов на одной дорожке конвейера"
    if code == "belt_cross_item_merge":
        return "Соседние ленты одного направления переносят разные предметы"
    if code == "side_load_without_upstream":
        return (f"Боковая подача в тайл конвейера{tile_txt} без тайла-продолжения "
                "сзади: это не боковая загрузка, а поворот/начало ленты сбоку; "
                "нужен конвейер слева/сзади по ходу движения ленты")
    if code == "power_no_poles":
        return "Электрические объекты есть, но столбы ЛЭП не расставлены"
    if code == "power_uncovered":
        return "Объект не покрыт ЛЭП"
    if code == "power_disconnected":
        return "Сеть ЛЭП не связна"
    if code == "inserter_no_belt":
        return "Манипулятор не достаёт до конвейера"
    if code == "inserter_no_machine":
        return "Манипулятор не достаёт до машины"
    if code == "mass_balance":
        return "Нарушен баланс потоков"
    if code == "net_missing":
        return "Нет конвейерной сети для потребляемого предмета"
    if code == "cross_machines":
        return "Количество машин в блоках не совпадает с планом"
    if code in ("underground_pair", "underground_role", "underground_item",
                "underground_direction", "underground_collinear", "underground_distance",
                "underground_distance_meta", "underground_intermediate_belt",
                "underground_kind"):
        return {
            "underground_pair": "У подземного конвейера нет ровно одного входа и выхода",
            "underground_role": "У пары подземного конвейера не указана роль вход/выход",
            "underground_item": "Пара подземного конвейера соединяет разные предметы/сети",
            "underground_direction": "Направления входа и выхода подземного конвейера различаются",
            "underground_collinear": "Вход и выход подземного конвейера не на одной линии",
            "underground_distance": "Слишком длинный подземный конвейер для выбранного тира",
            "underground_distance_meta": "Дистанция пары не совпадает с геометрией",
            "underground_intermediate_belt": "На промежуточном тайле подземки есть обычный конвейер",
            "underground_kind": "Метаданные пары подземки стоят не на конвейере",
        }[code]
    if code in ("pipe_mixing", "pipe_underground_unpaired", "pipe_underground_pair",
                "pipe_underground_role", "pipe_underground_fluid",
                "pipe_underground_direction", "pipe_underground_collinear",
                "pipe_underground_distance", "pipe_underground_distance_meta",
                "pipe_underground_interior_overlap", "pipe_underground_interior_occupied",
                "pipe_underground_interior_pipe", "pipe_underground_kind",
                "pipe_network_disconnected"):
        return {
            "pipe_mixing": "На одном тайле/в одной сети две разные жидкости",
            "pipe_underground_unpaired": "Подземная труба без пары",
            "pipe_underground_pair": "У подземной трубы нет ровно одного входа и выхода",
            "pipe_underground_role": "У подземной трубы не указана роль вход/выход",
            "pipe_underground_fluid": "Пара подземных труб соединяет разные жидкости",
            "pipe_underground_direction": "Направления входа и выхода подземной трубы различаются",
            "pipe_underground_collinear": "Вход и выход подземной трубы не на одной линии",
            "pipe_underground_distance": "Слишком длинная подземная труба для выбранного тира",
            "pipe_underground_distance_meta": "Дистанция пары труб не совпадает с геометрией",
            "pipe_underground_interior_overlap": "Две пары труб делят один подземный тайл",
            "pipe_underground_interior_occupied": "В подземном тайле стоит другая подземная труба",
            "pipe_underground_interior_pipe": "В подземном тайле стоит наземная труба той же жидкости",
            "pipe_underground_kind": "Поля подземной трубы стоят не на трубе",
            "pipe_network_disconnected": "Потребитель жидкости не связан с источником",
        }[code]
    if code in ("splitter_size", "splitter_shape", "splitter_net", "splitter_isolated"):
        return {
            "splitter_size": "Разделитель должен занимать ровно 2 тайла",
            "splitter_shape": "Габарит разделителя не соответствует направлению",
            "splitter_net": "Разделитель не принадлежит конвейерной сети",
            "splitter_isolated": "Разделитель не примыкает к конвейеру",
        }[code]
    if code == "cross_terminal":
        return "Терминал не связан с сетью"
    if code == "unknown_prototype":
        return "Неизвестный прототип"
    if code == "through_output_no_belt":
        return "Под транзитным выходом нет конвейера"
    if code == "through_output_item_mix":
        return "Под транзитным выходом конвейер другого предмета/сети"
    if code == "through_output_wrong_direction":
        return "Транзитный конвейер направлен в машину/манипулятор, а не вдоль ряда"
    if code == "through_output":
        return "Выход сбрасывает предмет напрямую на транзитный конвейер"
    label = WARNING_LABELS.get(code)
    if label:
        return f"{label}: {message}"
    return f"Неизвестное замечание: {message}"


def i18n_payload(display: dict[str, str]) -> dict[str, Any]:
    return {
        "display": display,
        "kinds": KINDS,
        "layers": LAYERS,
        "metrics": METRICS,
        "roles": ROLES,
        "severity": SEVERITY,
        "warnings": WARNING_LABELS,
    }
