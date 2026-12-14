# a1 — интегратор с Bambu Lab A1 Combo

Режет модели под A1 и отправляет их на печать по домашней сети. Им пользуется «Объём»
(кнопка «🖨 Напечатать на A1» под распилом), можно звать и руками.

- `server.py` — `a1.service`, только `127.0.0.1:8814`; API в docstring (status, jobs, send, control).
- `slicer.py` — Bambu Studio CLI в образе `a1-slicer` (`slicer/Dockerfile`, распакованный AppImage
  в `slicer/dl/squashfs-root`, не в git). Системные профили BBL разворачиваем сами (inherits/include),
  иначе CLI режет без стартового g-кода A1 и с весом 0. Машина `Bambu Lab A1 0.4 nozzle`,
  процесс `0.20mm Standard @BBL A1`, пластик по материалу или подтипу катушки из AMS.
  Ручная проверка: `.venv/bin/python slicer.py /tmp/out part.stl` (`SUPPORT=1` — с поддержками).
- `printer.py` — MQTT 8883 (`bblp` + код доступа, отчёт `device/<SN>/report`, A1 шлёт дельты)
  и FTPS 990 (implicit TLS, тот же TLS-сеанс в канале данных, без unwrap в конце).
  Печать — `project_file` с `ftp:///<файл>` (`A1_URL_PREFIX`), катушка — `ams_mapping`, сзади — `use_ams: false`.
- Доступ — `~/.claude/a1.env`: `A1_HOST`, `A1_SERIAL`, `A1_ACCESS_CODE`; вносится на странице токенов
  (группа «3D-принтер Bambu A1»), после записи `a1.service` перезапускается. Без них сервис только режет.
- На принтере: «Только LAN» + «Режим разработчика», иначе сторонний запуск печати не пройдёт.
- Задания — `data/jobs/<id>/job.json` и `plate.gcode.3mf`.

Обновить слайсер: скачать новый AppImage (ubuntu24.04) в `slicer/dl`, `--appimage-extract`,
удалить AppImage, `docker build -t a1-slicer slicer`.
