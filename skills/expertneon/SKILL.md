---
name: expertneon
description: По запросу «используй expertneon» или /expertneon привлекай Gemini 4 Neon High через agy-ge как советника до планирования для сравнения подходов либо для независимого ревью плана, реализации и исправлений.
---

# Gemini 4 Neon High через agy-ge

Прочитай `~/.cursor/skills/expertastra/WORKFLOW.md`. Для этого эксперта запускай

```bash
python3 "$HOME/.cursor/skills/expertastra/scripts/review.py" --expert expertneon --stage advice
```

Передай задачу через stdin. Для выбора подхода используй `advice` без плана и кода.
Для ревью замени этап на `plan` или `implementation` и добавь `--journal` по общей инструкции.
До любых доработок проверь `next_action`. При `stop_owner` остановись, при `supply_context` сначала дополни материалы. Не реализуй автоматически все замечания.
Если нужны оба эксперта, используй один запуск с `--expert both`.
При отсутствии общего файла сообщи об этом. Не подменяй эксперта своим ответом.
