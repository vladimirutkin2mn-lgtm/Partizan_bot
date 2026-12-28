"""Read saved Telegram search decisions for the operator. No search or write commands."""

import argparse
import json
import re
from datetime import UTC, datetime, timedelta, timezone

from app.runtime_store import get_runtime_store

_MSK = timezone(timedelta(hours=3))
_STATUS = {"OK": "Идёт наблюдение", "FINISHED": "Наблюдение завершено",
           "EMPTY": "Пока нет снимков", "UNAVAILABLE": "Отчёт недоступен"}
_STAGE = {"ADAPTIVE": "После прохода Telegram", "WEB": "Веб-поиск"}
_STEPS = {"ADAPTIVE": {"ADAPT", "WAIT"}, "WEB": {"COLLECT", "VERIFY", "WAIT"}}
_ACTION = {"ADAPT": "Ещё один раунд", "WAIT": "Ждать", "COLLECT": "Собрать адреса",
           "VERIFY": "Передать на проверку"}
_TARGET = {"COMMENT": "Комментарий", "REPLY": "Ответ", "STANDALONE_POST": "Отдельный пост",
           "ANY": "Любой формат"}
_REASON = {
    "NO_TASKS": "Нет задач", "SLOT_LIMIT": "Лимит мест", "COVERED": "Задачи обеспечены",
    "TOO_LATE": "Недостаточно времени", "PENDING": "Ожидается проверка",
    "VERIFY_BLOCKED": "Передача недоступна", "COLLECT_BLOCKED": "Сбор недоступен",
    "GAP": "Не хватает площадки", "BACKUP": "Нужна замена", "INCOMPLETE": "Неполные данные",
}
_PLAN = {
    "ENOUGH_TARGETS", "RESERVE_FULL", "RESERVE_EMPTY", "WAITING", "QUEUED", "NO_QUERY",
    "NA", "DISABLED", "PAUSED", "AWAITING_SCAN", "UNAVAILABLE", "STALE_SCAN", "PENDING_CHECKS",
}
_FACTS = ("attempted", "reserved", "released")


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC).isoformat() if stamp.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def _safe_row(row):
    # No free-form strings or identifiers in either output, including malformed snapshots.
    item = {key: _stamp(row.get(key)) for key in ("at", "deadline")}
    stage = row.get("stage")
    item["stage"] = stage if isinstance(stage, str) and stage in _STAGE else "UNKNOWN"
    for key in ("tasks", "covered", "reserved", "released"):
        value = row.get(key)
        item[key] = value if type(value) is int and value >= 0 else None
    for key, allowed, default in (
        ("a", _ACTION, "UNKNOWN"), ("b", _ACTION, "UNKNOWN"), ("reason", _REASON, "INCOMPLETE"),
        ("target", _TARGET, None),
        ("collection", _PLAN, "UNAVAILABLE"), ("verification", _PLAN, "UNAVAILABLE"),
    ):
        value = row.get(key)
        item[key] = value if isinstance(value, str) and value in allowed else default
    item["attempted"] = row["attempted"] if isinstance(row.get("attempted"), bool) else None
    for key in ("a", "b"):
        if item[key] not in _STEPS.get(item["stage"], ()):
            item[key] = "UNKNOWN"
    if item["stage"] != "WEB":
        item.update(dict.fromkeys(_FACTS))
    return item


def _comparison(rows):
    pairs = [
        (r["a"], r["b"]) for r in rows
        if all(r.get(key) in _STEPS.get(r.get("stage"), ()) for key in ("a", "b"))
    ]
    agreed = sum(a == b for a, b in pairs)
    return {
        "snapshots": len(rows), "comparable": len(pairs), "agreed": agreed,
        "different": len(pairs) - agreed, "unknown": len(rows) - len(pairs),
        "difference_rate": (len(pairs) - agreed) / len(pairs) if pairs else None,
    }


def summary(rows: list) -> dict:
    """Compare decisions, never credit a simulated action with an observed result."""
    stages = {stage: [r for r in rows if r.get("stage") == stage] for stage in _STAGE}
    facts = {}
    for key in _FACTS:
        values = [r[key] for r in stages["WEB"] if r.get(key) is not None]
        facts[key] = {"observed": len(values), "sum": sum(values) if values else None}
    return {
        **_comparison(rows), "stages": {key: _comparison(items) for key, items in stages.items()},
        "a_observed": facts, "b_observed": None,
    }


def _output(data):
    status = data.get("status")
    if status not in _STATUS:
        status = "UNAVAILABLE"
    rows = [_safe_row(r) for r in data.get("rows", [])] if status in ("OK", "FINISHED") else []
    release = data.get("release")
    return {
        "release": release if status != "UNAVAILABLE" and isinstance(release, str)
        and re.fullmatch("[a-f0-9]{8}", release) else None,
        "status": status,
        "start": _stamp(data.get("start")) if status != "UNAVAILABLE" else None,
        "end": _stamp(data.get("end")) if status != "UNAVAILABLE" else None,
        "rows": rows, "summary": summary(rows) if status != "UNAVAILABLE" else None,
    }


def _time(stamp):
    if not stamp:
        return "—"
    return datetime.fromisoformat(stamp).astimezone(_MSK).strftime("%d.%m.%Y %H:%M")


def _number(value):
    return "—" if value is None else str(value)


def _row(r):
    a, b = r["a"], r["b"]
    mark = "unknown" if "UNKNOWN" in (a, b) else ("diff" if a != b else "same")
    label = {"unknown": "Нет данных", "diff": "Различие", "same": "Совпадение"}[mark]

    def label_for(step):
        if r["stage"] == "ADAPTIVE" and step == "WAIT":
            return "Без доп. раунда"
        return _ACTION.get(step, "Нет данных")

    attempted = {True: 'Да', False: 'Нет', None: '—'}[r['attempted']]
    return f"""<tr><td>{_STAGE.get(r['stage'], '—')}<small>{_time(r['at'])}</small>
<small class="{mark}">{label}</small></td>
<td>{_TARGET.get(r['target'], '—')}<small>{_time(r['deadline'])}</small></td>
<td>{_number(r['covered'])} / {_number(r['tasks'])}</td>
<td>{label_for(a)}</td><td>{label_for(b)}
<small>{_REASON[r['reason']]}</small></td>
<td>{attempted}</td>
<td>{_number(r['reserved'])}</td><td>{_number(r['released'])}</td></tr>"""


_STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f3f6fa;color:#17263d;font:15px/1.45 system-ui,sans-serif}
main{max-width:1220px;margin:auto;padding:3vw}h1{font-size:clamp(24px,3vw,36px);margin:8px 0}
h2{font-size:19px;margin-top:30px}p,small{color:#4b5e76}small{display:block;font-size:13px}
b,.same{color:#066953}.diff{color:#9e4b07}.unknown{color:#56667a}strong{font-size:26px;display:block}
section{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px}
article,div{background:white;border:1px solid #dfe5ec;border-radius:12px}article{padding:16px}
div{overflow:auto}table{border-collapse:collapse;width:100%;font-size:14px}
th,td{text-align:left;padding:13px;border-bottom:1px solid #e6ebf0;vertical-align:top}
th{background:#e8eef5;white-space:nowrap}td:first-child{white-space:nowrap}
"""


def render_html(data: dict) -> str:
    result = _output(data)
    rows, counts = result["rows"], result["summary"]
    title = "Решения по поиску в Telegram"
    version = f" · {result['release']}" if result.get("release") else ""
    period = ""
    if result["start"] and result["end"]:
        period = f"<p>Период наблюдения с {_time(result['start'])} по {_time(result['end'])} МСК</p>"
    page = f"""<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><style>{_STYLE}</style><main><b>Partizan · {_STATUS[result['status']]}{version}</b>
<h1>{title}</h1>{period}
<p>Сравнение на заданном контрольном плане. A — текущий алгоритм, B только предлагает решение.
Результат B не измеряется.
Совпадения и различия показывают выбор первого шага. По ним нельзя определить победителя.</p>
<p>После первого прохода сравниваем решение о дополнительном раунде. Фоновый поиск возможен и без него.
Для веб-поиска шаг A показывает, что разрешает очередь проекта. Факт запроса указан отдельно.
Покрытие отражает запас на момент замера, включая подходящие тексты на согласовании.</p>"""
    if not rows:
        return page + "<p>Нет доступных снимков для сравнения.</p></main></html>"
    metrics = (("snapshots", "Снимки"), ("comparable", "Сопоставимы"), ("agreed", "Совпадения"),
               ("different", "Различия"), ("unknown", "Нет данных для пары"))
    page += "<section>" + "".join(
        f"<article>{label}<strong>{counts[key]}</strong></article>" for key, label in metrics
    ) + "</section><h2>Различия по этапам</h2><section>"
    for stage, label in _STAGE.items():
        stats = counts["stages"][stage]
        total, diff = stats["comparable"], stats["different"]
        rate, detail = "—", "Нет сопоставимых пар"
        if total:
            rate = f"{stats['difference_rate']:.0%}"
            if 0 < diff < total:
                rate = f"{stats['difference_rate']:.2%}".replace(".", ",")
            detail = f"Различий {diff} из {total} сопоставимых пар"
        page += f"<article>{label}<strong>{rate}</strong><small>{detail}</small></article>"
    n_web = counts["stages"]["WEB"]["snapshots"]
    page += "</section><h2>Подтверждённые действия A в записанных циклах веб-поиска</h2><section>"
    for key, label in zip(_FACTS, ("Запросы", "Адреса в резерв", "Адреса на проверку"), strict=True):
        fact = counts["a_observed"][key]
        page += (f"<article>{label}<strong>{_number(fact['sum'])}</strong>"
                 f"<small>Снимков с данными {fact['observed']} из {n_web}</small></article>")
    page += """</section><p>Суммы учитывают только известные значения. Прочерк означает отсутствие данных.
Адрес на проверке ещё не подтверждает возможность публикации.</p>
<h2>Снимки по времени, МСК</h2><div><table><thead><tr><th>Этап и замер</th><th>Формат и срок</th>
<th>Обеспечено / задач</th><th>Шаг A</th><th>Шаг B и причина</th><th>Запрос A</th>
<th>В резерв A</th><th>На проверку A</th></tr></thead><tbody>"""
    return page + "".join(_row(r) for r in rows) + "</tbody></table></div></main></html>"


def main(argv=None):
    from app.telegram_search_shadow import report

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--html", action="store_true", help="Render standalone HTML instead of JSON")
    args = parser.parse_args(argv)
    try:
        data = report(get_runtime_store(), now=datetime.now(UTC))
        output = render_html(data) if args.html else json.dumps(_output(data), ensure_ascii=False)
    except Exception:
        # Never forward database diagnostics or a corrupted snapshot to stdout.
        data = {"status": "UNAVAILABLE", "rows": []}
        output = render_html(data) if args.html else json.dumps(_output(data))
        print(output)
        return 2
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
