# Knowledge Factory на VPS · закрытый испытательный стенд

[Выбор машины и бюджет](10-VPS-CHOICE.md) · [Исправления после аудита](09-AUDIO-PILOT.md). Команды и число тестов ниже относятся к указанной исторической версии. Для новой приёмки нужно отдельно закрепить и проверить новый SHA.

Проверяемая версия **`2fbb7cfcbc16b68c6877e66f42fd6f60feb16cf4`** из `work/personal-1`.
[Результат аудита](VPS-AUDIT.md) · [Критерии приёмки](05-ACCEPTANCE.md) · [Группа](F03-PILOT.md).

**Что получится.** Один изолированный worker продолжает работу после закрытия SSH. Он принимает подготовленные владельцем досье F01, сверяет выдержки с предоставленным текстом и показывает пробелы. Подлинность первоисточника, независимость работ и смысл вывода проверяют люди. Тест A–G с имитацией внешних служб выполняется отдельно во время приёмки.

**Граница стенда.** Нет открытых портов, ключей, загрузки видео, платных API, синтеза речи и отправок. Сетевой доступ нужен администратору для установки Docker и сборки образа. Не переносите `.env`, cookies, старую БД, личные цели, дневники и переписку. Не запускайте `scripts/verify_vps.sh`, `kf test`, `kf run --legacy`, `run_daily.sh` или старый таймер. Они могут обращаться к внешним сервисам.

## 1. Проверка машины

Пример рассчитан на Linux x86-64 с Bash, Docker Engine с BuildKit, cgroup v2 и Python 3.12+. Целевая машина по спецификации — Ubuntu 26.04, 1 vCPU, 2 ГиБ RAM, 4 ГиБ swap и диск 30 ГБ. Используйте отдельный стенд и существующую учётную запись с доступом к Docker. Участникам доступ к Docker или SSH не нужен.

```bash
uname -m
cat /etc/os-release
ps -p 1 -o comm=
nproc
free -h
swapon --show
df -h / "$HOME"
stat -fc %T /sys/fs/cgroup
python3 --version
docker version
docker buildx version
docker info --format 'driver={{.Driver}} cgroup={{.CgroupDriver}} v{{.CgroupVersion}} root={{.DockerRootDir}}'
systemctl is-active factory-worker.service factory-bot.service knowledge-factory.service knowledge-factory.timer
systemctl is-enabled knowledge-factory.timer
docker ps --format '{{.Names}} {{.Status}}'
```

- На чистой машине отсутствие служб и таймера ожидаемо. Если работает прежний конвейер, есть cron для `run_daily.sh` или таймер включён, остановитесь и используйте отдельную машину. Гайд ничего не отключает в рабочей установке.
- Если Docker отсутствует, установите [Docker Engine и Buildx для своей версии Ubuntu](https://docs.docker.com/engine/install/ubuntu/) и проверьте команды снова. Не открывайте Docker API наружу. Запускайте команды под одной учётной записью с доступом к локальному сокету.
- Для приёмки нужны `cgroup2fs`, действующий драйвер cgroup, доступный swap и место на томах Docker и данных. При заполнении от 80% сначала освободите место. При 95% worker пропускает обработку. Флаг `--memory-swap=6g` означает сумму RAM и swap. Он не создаёт swap на хосте.

## 2. Перенос конкретной версии

На **своём компьютере** с настроенным чтением GitHub замените `vps` на свой SSH-алиас. Сверьте ключ хоста. Архив содержит только файлы выбранного коммита. Для приватного репозитория серверу не требуется выдавать доступ к GitHub.

```bash
(
  set -euo pipefail
  umask 077
  SHA=2fbb7cfcbc16b68c6877e66f42fd6f60feb16cf4
  SRC=$(mktemp -d)
  git clone --no-checkout --single-branch --branch work/personal-1 \
    https://github.com/kuv8lda/knowledgefactory.git "$SRC/repo"
  git -C "$SRC/repo" merge-base --is-ancestor "$SHA" origin/work/personal-1
  git -C "$SRC/repo" archive --format=tar.gz "$SHA" > "$SRC/src.tar.gz"
  (cd "$SRC" && sha256sum src.tar.gz > SHA256SUMS)
  ssh vps 'umask 077 && mkdir "$HOME/kf-lab-2fbb7cf"'
  scp "$SRC/src.tar.gz" "$SRC/SHA256SUMS" vps:kf-lab-2fbb7cf/
)
```

Если каталог уже существует, проверьте его содержимое и продолжите существующий стенд. Не затирайте его повторным копированием. Подключитесь через `ssh vps`. **Все дальнейшие команды выполняются на VPS**. После каждого нового входа задайте переменные заново.

```bash
umask 077
LAB="$HOME/kf-lab-2fbb7cf"
NAME=kf-lab-2fbb7cf
cd "$LAB"
```

## 3. Сборка и допуск

```bash
(
  set -euo pipefail
  cd "$LAB"
  sha256sum -c SHA256SUMS
  mkdir src
  tar -xzf src.tar.gz --no-same-owner -C src
  cd src
  docker build -f docker/test/Dockerfile -t kf-lab:2fbb7cf .
  IMAGE=$(docker image inspect kf-lab:2fbb7cf --format '{{.Id}}')
  printf '%s\n' "$IMAGE" > "$LAB/image.id"
)
```

Для повторной проверки уже собранного образа достаточно следующего блока. Тесты не монтируют данные стенда. Потребление памяти при сборке не входит в замеры worker.

```bash
(
  set -euo pipefail
  cd "$LAB/src"
  IMAGE=$(cat "$LAB/image.id")
  test -n "$IMAGE"
  printf 'pending\n' > "$LAB/acceptance"
  KF_TEST_IMAGE="$IMAGE" bash scripts/check_offline.sh 2>&1 | tee "$LAB/checks.log"
  printf '%s\n' "$IMAGE" > "$LAB/acceptance"
)
```

**Продолжайте только при коде 0.** Ожидаются одинаковые квота и период CPU, `2147483648` байт памяти, `4294967296` байт swap, активный swap, только интерфейс `lo`, 262 пройденных теста, Ruff и mypy без ошибок. В последней строке `"smoke": "ok"`, 1 источник до остановки и 2 после, 0 внешних операций и `"queue_restore_fenced": true`. Даже при зелёных тестах общий код 1 означает, что одна из проверок провалилась. Сохраните `checks.log`. При проблемах с лимитами проверьте cgroup v2, делегирование Docker и swap хоста.

## 4. Запуск одной службы без сети

Первый запуск создаёт **новую** директорию данных рядом с исходниками. При обычном перезапуске используйте `docker start` из раздела 7. Если Docker работает с отдельным user namespace remapping, сначала проверьте доступ к новому каталогу в таком режиме. Не ослабляйте права до 0777.

```bash
(
  set -euo pipefail
  cd "$LAB"
  IMAGE=$(cat image.id)
  test -n "$IMAGE"
  test "$(cat acceptance)" = "$IMAGE"
  mkdir -m 700 instance instance/config.local
  cat >instance/config.local/personal.json <<'JSON'
{
  "timezone": "UTC", "collect": false, "delivery": false, "prices": {},
  "archive_budget_usd": 0, "monthly_budget_usd": 0,
  "backup": true, "steps_per_pass": 1, "poll_seconds": 30
}
JSON
  RUN_AS="$(id -u):$(id -g)"
  if docker info --format '{{json .SecurityOptions}}' | grep -q rootless; then
    RUN_AS=0:0
  fi
  docker run -d --init --name "$NAME" --restart=no --pull=never \
    --memory=2g --cpus=1 --memory-swap=6g --network=none \
    --read-only --cap-drop=ALL --security-opt=no-new-privileges \
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777 \
    --log-driver=local --log-opt max-size=5m --log-opt max-file=3 \
    --user "$RUN_AS" --env KNOWLEDGE_FACTORY_HOME=/kf \
    --mount "type=bind,src=$LAB/instance,dst=/kf" \
    "$IMAGE" sh -ec 'umask 077; exec kf run --service'
  for attempt in {1..60}; do
    if docker logs --tail 2 "$NAME" 2>&1 | grep -q '"delivery": "disabled"'; then
      break
    fi
    sleep 2
  done
  docker exec "$NAME" kf doctor
  docker exec "$NAME" kf queue-status --json
  docker exec "$NAME" kf monitor --once
  docker logs --tail 3 "$NAME"
)
```

В `doctor` проверьте `plan_present=true`, `database_present=true`, `ffmpeg_present=true`, `collect_enabled=false`, `delivery_enabled=false`, `priced_phases=[]`. В журнале ожидается `profile_missing`. Профиль не требуется для F01. Пустая видеоочередь нормальна. Результат `queue-status` с кодом 2 означает, что база ещё не создана или недоступна. Посмотрите `docker logs --tail 20 "$NAME"`. Второй worker не запускайте. `monitor --once` проверяет состояние один раз, алерты появляются в терминале. Отдельного постоянно работающего бота в этом режиме нет.

## 5. Первая работа и реальные исследования

Сначала пройдите два вымышленных источника. На создание досье обычно нужно два прохода worker. Время ожидания зависит от нагрузки и очереди. Файл с примером создаётся один раз.

```bash
(
  set -euo pipefail
  cd "$LAB"
  set -C
  docker exec -i "$NAME" python -I - --example \
    < src/scripts/check_vps_stage.py > instance/config.local/demo.json
  docker exec "$NAME" kf research submit /kf/config.local/demo.json \
    | python3 -c 'import json,sys; print(json.load(sys.stdin))' > demo.id
)
docker exec "$NAME" kf research show "$(cat "$LAB/demo.id")" | python3 -m json.tool
```

Повторите последнюю команду через 60–90 секунд. Для примера ожидаются `queue_status=finished`, `status=completed`, два источника, `competing_accounts` и `spent_nanos=0`. `queued` означает ожидание. `partial` возможен при истечении срока или недостатке проверенных выдержек. Даже `completed` означает только завершение локальной сверки и наличие как минимум двух подходящих выдержек.

**Для настоящего вопроса** выберите два доступных для такого использования опубликованных первоисточника. Подготовьте новый JSON по образцу. Укажите цель, тему, версию, срок в секундах Unix UTC, разные ID и HTTPS-ссылки, доступ, разделы, текст, точные цитаты, происхождение, отношение к тезису и ограничения. Удалите все вымышленные поля примера. Метка `full` подходит только при фактическом доступе к полному тексту. Одна выдержка должна встречаться в предоставленном тексте ровно один раз. Укажите честные `line` и `stance`. У программы нет проверки независимости авторов или подлинности файла по URL. Оставьте `budget_nanos=0`.

```bash
cd "$LAB"
cp -n instance/config.local/demo.json instance/config.local/study-01.json
date -u -d '+2 days' +%s
vi instance/config.local/study-01.json
```

После ручной проверки файла выполните следующий блок. Команда `show` раскрывает досье в личном терминале. Не публикуйте его целиком.

```bash
(
  set -euo pipefail
  cd "$LAB"
  set -C
  python3 -m json.tool instance/config.local/study-01.json >/dev/null
  docker exec "$NAME" kf research submit /kf/config.local/study-01.json \
    | python3 -c 'import json,sys; print(json.load(sys.stdin))' > study-01.id
)
docker exec "$NAME" kf research show "$(cat "$LAB/study-01.id")" | python3 -m json.tool
```

Одинаковый вход получает тот же ID. Изменённый файл создаёт другое досье, поэтому версионируйте имена и храните исходники отдельно. Не загружайте данные, подлежащие отзыву, во внутреннюю БД F01. Управления доступом и удаления досье через CLI пока нет. `research web` отправляет фразу в Crossref и в изолированной сети работать не будет. Автоматическая обработка видео и извлечение механизмов внешней моделью в этом режиме выключены.

**Для добровольцев** используйте [ручной протокол F03](F03-PILOT.md). Получите согласие 2–4 человек, выберите 2–3 вопроса и договоритесь об отзыве пакетов. До обсуждения зафиксируйте исходную задачу. После обсуждения дайте новую сопоставимую. Сравните время, ошибки, перенос и способность указать границы вывода. Каждый рецензент проверяет конкретную версию независимо. Вручную передавайте только одобренный пакет публичных знаний. Имена, согласия, личные ответы и отзывы храните отдельно у участников. Не выдавайте аккаунты, токены, доступ к серверу или БД.

## 6. Наблюдение и восстановление

После пробных перезапусков начните отсчёт заново. Сохраните замеры при запуске, под нагрузкой и через 24 часа при том же ID образа и времени старта. Сначала проверьте журнал на отсутствие личных данных.

```bash
(
  set -euo pipefail
  date -u
  docker inspect --format '{{.Image}} {{.State.StartedAt}} {{.State.Running}} {{.State.OOMKilled}} {{.RestartCount}} {{.HostConfig.NetworkMode}}' "$NAME"
  docker stats --no-stream "$NAME"
  docker exec "$NAME" sh -ec 'cd /sys/fs/cgroup
    for n in cpu.max cpu.stat memory.max memory.current memory.peak memory.events memory.swap.max memory.swap.current; do
      if test -r "$n"; then echo "$n"; cat "$n"; fi
    done'
  docker exec "$NAME" kf queue-status --json
  docker exec "$NAME" kf monitor --once
  docker logs --tail 3 "$NAME"
  du -sh "$LAB/instance"
  df -h "$LAB"
) 2>&1 | tee -a "$LAB/measurements.log"
```

Ручные замеры сами по себе не доказывают непрерывную нагрузку. Пустая очередь может через сутки дать `worker_progress_stalled`. Сверяйте время последнего цикла и статус досье. Растущие счётчики OOM, ошибки SQLite, неопределённые операции, изменение ID образа, незапланированный рестарт или внешняя активность требуют остановки и разбора. Не воспроизводите нехватку памяти или диска на рабочем хосте.

**Проверяемая копия очереди.** Ежедневный архив появляется в `instance/backups/ГГГГ-ММ-ДД` по UTC. Ротации архивов нет. Для отдельной контрольной точки остановите подачу новых заданий и выполните команды.

```bash
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
(
  set -euo pipefail
  docker exec "$NAME" kf backup "/kf/backups/test-$STAMP"
  docker exec "$NAME" kf restore "/kf/backups/test-$STAMP" "/kf/restore-$STAMP"
  docker exec "$NAME" kf queue-status --database "/kf/restore-$STAMP/queue.sqlite3" --json
)
```

Сравните SHA-256 и счётчики в ответах. Восстановленная копия блокирует новые внешние операции. Сохраняйте эту блокировку до сверки квитанций. Не удаляйте `restore_fence` вручную и не используйте `mark-sent` для SQLite.

**Отдельная копия F01.** `kf backup` не содержит `research.sqlite3`, PDI, аудио и файлов конфигурации. После первого досье остановите стенд и проверьте отдельную копию. При любой ошибке оставьте оригинал в покое. Новая директория создаётся с запретом перезаписи.

```bash
(
  set -euo pipefail
  cd "$LAB"
  docker stop -t 60 "$NAME"
  test "$(docker inspect --format '{{.State.Running}}' "$NAME")" = false
  COPY="$LAB/study-copy-$(date -u +%Y%m%dT%H%M%SZ)"
  python3 - "$LAB/instance" "$COPY" <<'PY'
import os, sqlite3, sys
from contextlib import closing
from pathlib import Path
os.umask(0o077)
src, dst = map(Path, sys.argv[1:])
dst.mkdir(mode=0o700)
db = src / 'config.local/research.sqlite3'
with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as live, closing(sqlite3.connect(dst / 'research.sqlite3')) as copy:
    live.backup(copy)
    for conn in (live, copy):
        if conn.execute('pragma integrity_check').fetchall() != [('ok',)] or conn.execute('pragma foreign_key_check').fetchall():
            sys.exit('FAIL')
    query = 'select (select count(*) from jobs), (select count(*) from results)'
    if live.execute(query).fetchone() != copy.execute(query).fetchone():
        sys.exit('MISMATCH')
    print('F01 snapshot OK', copy.execute(query).fetchone())
PY
  (cd "$COPY" && sha256sum research.sqlite3 > SHA256SUMS && sha256sum -c SHA256SUMS)
  mkdir -m 700 "$COPY/check" "$COPY/check/config.local"
  cp "$COPY/research.sqlite3" "$COPY/check/config.local/"
  IMAGE=$(cat image.id)
  docker run --rm --pull=never --network=none --memory=2g --cpus=1 --memory-swap=6g \
    --read-only --cap-drop=ALL --security-opt=no-new-privileges \
    --user "$(docker inspect --format '{{.Config.User}}' "$NAME")" \
    --env KNOWLEDGE_FACTORY_HOME=/kf \
    --mount "type=bind,src=$COPY/check,dst=/kf" \
    "$IMAGE" kf research show "$(cat demo.id)" \
    | python3 -c 'import sys,json; d=json.load(sys.stdin); sys.exit(0 if d["status"]=="completed" and len(d["sources"])==2 else 1)'
  docker start "$NAME"
)
```

Копия на том же диске не защищает от потери VPS. Сохраняйте исходные файлы исследований у владельца. Для внешней резервной копии отдельно согласуйте шифрование, получателя, срок хранения и восстановление ключа. Блок проверяет чтение демонстрационного досье в одноразовом контейнере на копии. Для другой работы подставьте её ID и ожидаемое число источников. Основную БД не заменяйте.

## 7. Остановка и откат

```bash
docker stop -t 60 "$NAME"
docker inspect --format '{{.State.Status}} {{.State.ExitCode}}' "$NAME"
# Когда требуется снова запустить тот же экземпляр
docker start "$NAME"
docker logs --tail 5 "$NAME"
```

Стенд сохраняется на диске. После перезагрузки машины его требуется запустить явно. Для возврата к состоянию до испытаний достаточно остановить стенд. Старые сервисы и каталоги этим маршрутом не менялись. При следующей версии сохраните старый образ и каталог, остановите старый контейнер, разверните новую версию в другом каталоге и работайте на согласованной копии. При отказе остановите новую версию, сохраните новые результаты отдельно и верните прежний образ с его совместимыми данными. Не подключайте старый код к БД после миграции.

**Дальнейший допуск.** Этот стенд не проверяет изоляцию двух systemd-служб. Для A16–A18 нужны отдельный ограниченный стенд с PID 1 systemd и делегированными cgroup, испытание гибели worker и выживания bot, проверка StartLimit, замеры под нагрузкой, непрерывные 24 часа на одном SHA и полный откат. Перед подключением поставщиков нужны проверенные тарифы, лимиты, входы, получатель и отдельное разрешение владельца. Затем сверяют минимальный реальный пример и не менее 20 реальных карточек по [матрице](05-ACCEPTANCE.md).
