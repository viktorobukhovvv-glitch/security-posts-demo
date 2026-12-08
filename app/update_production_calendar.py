from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from app.database import import_production_calendar, init_db


def update_year(year: int) -> int:
    source = (
        "https://raw.githubusercontent.com/isdayoff/calendars/main/"
        f"db/{year}/ru{year}.json"
    )
    request = Request(source, headers={"User-Agent": "security-posts-demo/1.0"})
    try:
        with urlopen(request, timeout=15) as response:
            calendar_data = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Не удалось загрузить календарь на {year} из {source}: {exc}"
        ) from exc

    if calendar_data.get("year") != year:
        raise ValueError(f"Источник вернул календарь не за {year} год")
    init_db()
    return import_production_calendar(calendar_data, source, replace_year=True)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Использование: python -m app.update_production_calendar ГОД")
    try:
        year = int(sys.argv[1])
    except ValueError as exc:
        raise SystemExit("Год должен быть целым числом") from exc
    imported = update_year(year)
    print(f"Календарь РФ на {year} год обновлён: записей {imported}.")


if __name__ == "__main__":
    main()
