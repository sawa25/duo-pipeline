---
name: expertastra
description: Применяй по запросу «используй expertastra» или /expertastra. Независимая проверка плана и реализации с помощью Codex через codex-kz, включая повторное ревью исправлений.
---

# Codex через codex-kz

Сначала прочитай общие инструкции в `~/.cursor/skills/expertastra/WORKFLOW.md` и следуй им на протяжении задачи. Для всех проверок используй `--expert expertastra`. Если запрошена реализация, по умолчанию нужны оба этапа.

Проверка плана

```bash
python3 "$HOME/.cursor/skills/expertastra/scripts/review.py" --expert expertastra --stage plan
```

Проверка кода

```bash
python3 "$HOME/.cursor/skills/expertastra/scripts/review.py" --expert expertastra --stage implementation
```

При каждом вызове передавай материалы через stdin. Если общий файл недоступен или эксперт не ответил, остановись и сообщи о проблеме.
