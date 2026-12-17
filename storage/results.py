from datetime import datetime, date
from decimal import Decimal
from pathlib import Path
import json
import math


def json_safe(value):
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (Decimal, Path)):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    return value


def dumps(value, **kwargs):
    return json.dumps(json_safe(value), ensure_ascii=False, allow_nan=False, **kwargs)
