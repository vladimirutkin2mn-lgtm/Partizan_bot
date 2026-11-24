"""Replay decision handling in memory from a private #625 report; no provider calls."""

from __future__ import annotations

import argparse
import copy
import json
from collections import Counter
from pathlib import Path

from app.runtime_store import MemoryRuntimeStateStore
from app.telegram_community_registry import TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, TelegramCommunityRegistry


def replay(report: dict) -> dict:
    store = MemoryRuntimeStateStore()
    product_id = report["product_id"]
    for row in report["data"]["icp_generation"]:
        if row.get("product_id") == product_id:
            store.put("icp_generation", product_id, copy.deepcopy(row))
    rows = [
        copy.deepcopy(row)
        for row in report["data"][TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE]
        if row.get("product_id") == product_id
    ]
    registry = TelegramCommunityRegistry(store)
    for row in rows:
        store.put(TELEGRAM_COMMUNITY_REGISTRY_NAMESPACE, row["id"], row)
        registry._index_aliases(product_id, row)
    before = {
        str(row["metadata"].get("handle") or "").casefold(): (row.get("audience_fit") or {}).get("confirmed")
        is True
        for row in rows
    }
    corrected = registry.apply_reviewed_corrections(product_id)
    output = []
    for row in registry.list_for_product(product_id):
        metadata = registry.hydrate_metadata(row)
        handle = str(metadata.get("handle") or "").casefold()
        decision = metadata.get("audience_decision", "UNKNOWN")
        output.append(
            {
                "handle": handle,
                "before": "CONFIRMED" if before.get(handle) else "UNKNOWN",
                "after": decision,
                "reason": metadata.get("community_fit_reason") or "NOT_EVALUATED",
                "next_step": {
                    "CONFIRMED": "LATEST_POST_ONLY",
                    "REJECTED": "SKIP",
                    "UNKNOWN": "INITIAL_AUDIENCE_ASSESSMENT",
                }[decision],
            }
        )
    return {
        "status": "OFFLINE_REPLAY_ONLY",
        "source_generated_at": report.get("generated_at"),
        "source_revision_validation": "Stored row revisions; projected facts cannot revalidate live scope",
        "counts": dict(Counter(row["after"] for row in output)),
        "corrected": corrected,
        "side_effects": {"provider_calls": 0, "llm_calls": 0, "production_writes": 0},
        "communities": sorted(output, key=lambda row: row["handle"]),
    }


def markdown(result):
    lines = [
        "# Отбор сообществ: replay сохранённого пула — 25.11.2026",
        "",
        "Это **офлайн-проверка кода ветки**, не обновление production и не новая оценка LLM.",
        f"Источник: срез `{result['source_generated_at']}` из read-only диагностики #625.",
        "В память загружены реестр и 12 ICP. Проекция карточки продукта не позволяет повторно",
        "подтвердить её фактический fingerprint: использованы версии, записанные у решений.",
        "В production исправления дополнительно проверяют текущие версии продукта и ЦА.",
        "",
        "До: 10 подтверждённых записей, 17 не оценено. После обработки кода:",
        "",
        f"- Подтверждены: **{result['counts'].get('CONFIRMED', 0)}**; прежние ручные решения сохранены.",
        f"- Отклонены: **{result['counts'].get('REJECTED', 0)}**; две точечные коррекции криптосообществ.",
        f"- Ещё не оценены: **{result['counts'].get('UNKNOWN', 0)}**; не объявлены неподходящими без оценки.",
        "- Новых поисков, чтений Telegram, LLM-вызовов и боевых записей: **0**.",
        "",
        "Коррекции — редакционный разбор ассистентом ошибочных совпадений после замечания",
        "владельца о криптосообществах. Это не новая оценка модели или 27 оценок владельца.",
        "Web3 hiring/accelerator не соответствуют интересам FemDom; прежние основания —",
        "только `experience`/`introductions`. Исправление привязано к исходному продукту,",
        "ЦА, сообществу и точному старому основанию; оно не является общей блокировкой криптотематики.",
        "",
        "| Сообщество | Было | Решение ветки | Дальнейшее действие | Основание |",
        "|---|---|---|---|---|",
    ]
    names = {"CONFIRMED": "Подходит", "REJECTED": "Не подходит", "UNKNOWN": "Не оценено"}
    steps = {
        "LATEST_POST_ONLY": "Последний пост и доступ",
        "SKIP": "Пропустить без чтений/LLM",
        "INITIAL_AUDIENCE_ASSESSMENT": "Первичная смысловая оценка",
    }
    for row in result["communities"]:
        lines.append(
            f"| @{row['handle']} | {names[row['before']]} | {names[row['after']]} | "
            f"{steps[row['next_step']]} | {row['reason']} |"
        )
    lines += [
        "",
        "Новые посты и возможность написать в этом replay не проверялись.",
        "[Отдельная production-проверка Bizarre /8706](2026-11-25-bizarre-guest-access.md)",
        "подтвердила READY после #627. Для остальных строк свежий доступ этим отчётом не установлен.",
        "Новый семантический отбор ещё не калиброван на независимой выборке: тесты проверяют",
        "контракт и повторные расходы; точность модели на всех сообществах не установлена.",
        "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("--markdown", type=Path)
    args = parser.parse_args()
    result = replay(json.loads(args.report.read_text()))
    if args.markdown:
        args.markdown.write_text(markdown(result))
    print(
        json.dumps({key: value for key, value in result.items() if key != "communities"}, ensure_ascii=False)
    )
