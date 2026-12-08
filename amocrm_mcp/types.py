"""Типы параметров, терпимые к тому, как их передаёт ИИ-модель или человек.

Модели часто присылают одно значение вместо списка ("Продажи" вместо ["Продажи"]), список строкой
("1, 2, 3"), объект вместо списка объектов, цену с пробелами и валютой ("150 000 ₽"). Строгая проверка
отклоняла такие вызовы целиком — здесь они приводятся к нужному виду до проверки типов."""
from __future__ import annotations

import json
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any

from pydantic import BeforeValidator

_SPLIT = re.compile(r"\s*[,;\n]\s*")


def as_list(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, (list, tuple, set)):
        return [x.strip() if isinstance(x, str) else x for x in v if not (isinstance(x, str) and not x.strip())]
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        if s.startswith("[") and s.endswith("]"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    return as_list(parsed)
            except ValueError:
                pass
        parts = [p for p in _SPLIT.split(s) if p]
        return parts if len(parts) > 1 else [s]
    return [v]  # число, объект → список из одного элемента


class ListOf:
    """ListOf[int] — list[int], который принимает и одно значение, и строку «a, b, c»."""

    def __class_getitem__(cls, item):
        return Annotated[list[item], BeforeValidator(as_list)]


_MULT = {"к": 1_000, "k": 1_000, "тыс": 1_000, "т": 1_000, "млн": 1_000_000, "м": 1_000_000, "m": 1_000_000}


def parse_money(v: Any) -> Any:
    """'150 000 ₽' → 150000, '1 500,50' → 1501, '1,5 млн' → 1500000, 1500.7 → 1501."""
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return _round(v)
    s = str(v).strip().lower().replace(" ", " ").replace(" ", " ")
    if not s:
        return None
    m = re.fullmatch(r"([-+]?[\d\s.,]+)\s*(тыс|млн|к|k|т|м|m)?\.?\s*(?:₽|руб(?:лей|ля|ль)?\.?|р\.?|rub|\$|usd|€|eur)?", s)
    if not m:
        return v  # пусть проверка типов вернёт понятную ошибку
    num = m.group(1).replace(" ", "")
    if "," in num and "." in num:  # 1.500,50 или 1,500.50
        num = num.replace(".", "").replace(",", ".") if num.rfind(",") > num.rfind(".") else num.replace(",", "")
    elif num.count(",") == 1 and len(num.split(",")[1]) != 3:
        num = num.replace(",", ".")
    else:
        num = num.replace(",", "")
    if num.count(".") > 1:
        num = num.replace(".", "")
    try:
        val = float(num)
    except ValueError:
        return v
    return _round(val * _MULT.get(m.group(2) or "", 1))


def _round(x: float) -> int:
    return int(Decimal(str(x)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


Money = Annotated[int, BeforeValidator(parse_money)]


def parse_int(v: Any) -> Any:
    if isinstance(v, str) and re.fullmatch(r"\s*[-+]?\d+(?:[.,]0+)?\s*", v):
        return int(float(v.strip().replace(",", ".")))
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


Int = Annotated[int, BeforeValidator(parse_int)]

_TRUE = {"1", "true", "yes", "y", "on", "да", "д", "+", "истина", "вкл"}
_FALSE = {"0", "false", "no", "n", "off", "нет", "н", "-", "ложь", "выкл", ""}


def parse_bool(v: Any) -> Any:
    if isinstance(v, str):
        s = v.strip().lower()
        if s in _TRUE:
            return True
        if s in _FALSE:
            return False
    return v


Bool = Annotated[bool, BeforeValidator(parse_bool)]
