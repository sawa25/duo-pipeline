---
name: expertneon
description: Применяй по запросу «используй expertneon» или /expertneon. Независимая проверка плана и реализации с помощью Gemini 4 Neon High через agy-ge, включая повторное ревью исправлений.
---

# Gemini 4 Neon High через agy-ge

Сначала прочитай общие инструкции в `~/.cursor/skills/expertastra/WORKFLOW.md` и следуй им на протяжении задачи. Для всех проверок используй `--expert expertneon`. Если запрошена реализация, по умолчанию нужны оба этапа.

Проверка плана

```bash
python3 "$HOME/.cursor/skills/expertastra/scripts/review.py" --expert expertneon --stage plan
```

Проверка кода

```bash
python3 "$HOME/.cursor/skills/expertastra/scripts/review.py" --expert expertneon --stage implementation
```

При каждом вызове передавай материалы через stdin. Если общий файл недоступен или эксперт не ответил, остановись и сообщи о проблеме.
