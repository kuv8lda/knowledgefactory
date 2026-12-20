# Одноразовая локальная VM для A16–A18

19.12.2026: владелец подтвердил /dev/kvm, QEMU, virt-install, 261 ГиБ свободного места, Delegate=yes у Docker, возможность 24 часов работы ПК. Это разрешает подготовку локального стенда, не внешний пилот. Доступ текущего UID к /dev/kvm ещё проверить. Стенд не является доказательством приёмки.

Цель: Ubuntu 26.04 в отдельном диске, 6 ГиБ RAM гостя, 2 vCPU, 40 ГиБ виртуального диска. Внутри гостя контейнер приложения ограничивается 1 CPU, 2 ГиБ RAM, 4 ГиБ swap и сетью none. Сеть гостя нужна только для получения официальных пакетов и локальной передачи снимка. Не монтировать домашнюю директорию, диски хоста, сокет Docker или реальные данные. Не использовать рабочие ключи. Ключ SSH создаётся специально для этой VM; порт только на loopback. Никаких изменений существующих учётных записей, VPS или master.

## 1. Подготовка на компьютере владельца

Нужны QEMU, qemu-img, curl, gpgv, ssh-keygen, cloud-localds и официальный Ubuntu cloud image keyring. Если cloud-localds отсутствует, владелец может установить только утилиту `sudo apt install --no-install-recommends cloud-image-utils`. Не добавлять пользователя в группы и не менять права /dev/kvm ради прогона. Если keyring отсутствует, установить официальный пакет ubuntu-cloudimage-keyring через apt или остановиться.

```bash
(
  set -euo pipefail
  umask 077
  test -r /dev/kvm && test -w /dev/kvm
  command -v cloud-localds
  test -r /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg
  VM="$HOME/Downloads/kf-systemd-lab"
  mkdir -m 700 "$VM"
  cd "$VM"
  IMG=ubuntu-26.04-server-cloudimg-amd64.img
  URL=https://cloud-images.ubuntu.com/releases/26.04/release
  for f in "$IMG" SHA256SUMS SHA256SUMS.gpg; do
    curl -fL --retry 2 -o "$f" "$URL/$f"
  done
  gpgv --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg SHA256SUMS.gpg SHA256SUMS
  awk -v file="$IMG" '$2 == file || $2 == "*" file' SHA256SUMS | tee image.sha256
  test "$(wc -l <image.sha256)" -eq 1
  sha256sum -c image.sha256
  qemu-img convert -O qcow2 "$IMG" lab.qcow2
  qemu-img resize lab.qcow2 40G
  ssh-keygen -t ed25519 -N '' -f lab_ed25519
  cat >user-data <<YAML
#cloud-config
hostname: kf-systemd-lab
ssh_pwauth: false
disable_root: true
users:
  - name: kf-lab
    shell: /bin/bash
    lock_passwd: true
    sudo: ALL=(ALL) NOPASSWD:ALL
    ssh_authorized_keys:
      - $(cat lab_ed25519.pub)
packages:
  - docker.io
YAML
  printf 'instance-id: kf-systemd-lab-01\nlocal-hostname: kf-systemd-lab\n' >meta-data
  cloud-localds seed.img user-data meta-data
  qemu-system-x86_64 -enable-kvm -cpu host -smp 2 -m 6144 \
    -drive file=lab.qcow2,format=qcow2,if=virtio \
    -drive file=seed.img,format=raw,if=virtio,readonly=on \
    -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:22224-:22 \
    -display none -monitor none -serial file:boot.log -daemonize -pidfile qemu.pid
)
```

Команда создаёт новый каталог и останавливается, если он уже существует. При частичном сбое не перезаписывать его; проверить точную причину. Источники официальной документации: [образ Ubuntu](https://cloud-images.ubuntu.com/releases/26.04/release/), [проверка подписи](https://ubuntu.com/docs/public-images/public-images-how-to/verify-image-checksum/), [NoCloud](https://docs.cloud-init.io/en/22.3/topics/datasources/nocloud.html), [QEMU](https://www.qemu.org/docs/master/system/qemu-manpage.html).

## 2. Проверка загрузки

Подождать несколько минут. Вход только по локальному порту, в отдельный known_hosts, без SSH-agent и конфигурации рабочих аккаунтов. При первом входе сверить отпечаток ключа хоста со строками cloud-init в boot.log. Не передавать приватный ключ и не публиковать полные логи загрузки.

```bash
VM="$HOME/Downloads/kf-systemd-lab"
ssh -F /dev/null -i "$VM/lab_ed25519" -o IdentitiesOnly=yes -o IdentityAgent=none \
  -o UserKnownHostsFile="$VM/known_hosts" -p 22224 kf-lab@127.0.0.1
```

**Только в госте**, после успешной загрузки и проверки имени:

```bash
(
  set -euo pipefail
  test "$(hostname)" = kf-systemd-lab
  cloud-init status --wait
  cat /etc/os-release
  free -h
  df -h /
  sudo docker --version
  sudo docker info --format 'CgroupDriver={{.CgroupDriver}} CgroupVersion={{.CgroupVersion}}'
  sudo systemctl show docker.service -p Delegate -p ControlGroup
  swapon --show
)
```

Передать только вывод этого блока. Если не хватает swap, не применять команды на хосте: подготовить отдельный файл 4 ГиБ в госте следующим шагом. Приёмку A16–A18 не начинать, пока не подготовлены безопасная делегация cgroup, отдельный образ systemd, точные ограничения и синтетическая нагрузка. Запуск systemd в самой VM вместо ограниченного Docker не засчитывать. Не использовать `--privileged`, хостовый cgroup namespace либо доступ к корневому cgroup или Docker socket.

Выход из гостя: `exit`. Для штатного выключения позже использовать `sudo poweroff` только внутри гостя после сохранения результатов. До независимого 24-часового теста требуется подтвердить работу пары unit, остановить упражнения со сбоями и начать новый непрерывный интервал. Не активировать F01–F03/R06–R07.

## 3. Проверка лимитов в госте

Владелец подтвердил загрузку Ubuntu 26.04.1, cloud-init done, 5,8 ГиБ RAM, 36 ГиБ свободного диска, Docker 29.1.3, systemd cgroup v2, Delegate=yes. Подпись и SHA-256 исходного образа прошли. Swap в госте отсутствует. Добавить только в одноразовой VM, не на основном ПК:

```bash
(
  set -euo pipefail
  test "$(hostname)" = kf-systemd-lab
  sudo test ! -e /swap-kf-lab
  sudo install -m 600 /dev/null /swap-kf-lab
  sudo fallocate -l 4G /swap-kf-lab
  sudo mkswap /swap-kf-lab
  sudo swapon /swap-kf-lab
  swapon --show
  free -h
)
```

При повторном входе проверить `swapon --show` и не создавать файл снова. После reboot нужно активировать существующий файл повторно; не изменяем fstab на этом шаге.

На основном ПК (выйти из SSH через exit) переносим только уже протестированный образ, без файлов домашней директории. Сравнить идентификатор образа до и после локально, не передавать приватные ключи или образ в чат:

```bash
(
  set -euo pipefail
  VM="$HOME/Downloads/kf-systemd-lab"
  IMAGE=kf-pilot:6b00962
  SSH=(ssh -F /dev/null -i "$VM/lab_ed25519" -o IdentitiesOnly=yes
    -o IdentityAgent=none -o StrictHostKeyChecking=yes
    -o UserKnownHostsFile="$VM/known_hosts" -p 22224 kf-lab@127.0.0.1)
  LOCAL_ID=$(docker image inspect --format '{{.Id}}' "$IMAGE")
  test "$("${SSH[@]}" hostname)" = kf-systemd-lab
  docker save "$IMAGE" | "${SSH[@]}" sudo docker load
  GUEST_ID=$("${SSH[@]}" sudo docker image inspect --format '{{.Id}}' "$IMAGE")
  test "$LOCAL_ID" = "$GUEST_ID"
  echo IMAGE_ID_MATCH
  git -C "$HOME/Downloads/kf-pilot" show 6b00962:scripts/check_limits.sh |
    "${SSH[@]}" sudo docker run -i --rm --pull=never --memory=2g --cpus=1 --memory-swap=6g --network=none --cgroupns=private "$IMAGE" sh -e
  "${SSH[@]}" sudo docker run -i --rm --pull=never --memory=2g --cpus=1 --memory-swap=6g --network=none --cgroupns=private "$IMAGE" sh -e <<'PROBE'
cat /proc/self/cgroup
awk '$5=="/sys/fs/cgroup"{print $4,$5,$6}' /proc/self/mountinfo
if test -w /sys/fs/cgroup; then echo CGROUP_WRITABLE; else echo CGROUP_READ_ONLY; fi
PROBE
)
```

Ожидаются IMAGE_ID_MATCH, лимиты 100000 100000 / 2147483648 / 4294967296, активный swap и только lo. Передать эти результаты и состояние cgroup (без секретов). Не открывать cgroup root на запись всему контейнеру для systemd. Успешная проверка не доказывает возможность systemd создавать дочерние cgroup и не запускает сутки наблюдения. При read-only требуется отдельный безопасный делегированный runtime либо статус BLOCKED.

## 4. Независимая часть A18 при недоступном systemd

Владелец подтвердил IMAGE_ID_MATCH и лимиты (CPU 100000/100000, RAM 2147483648, swap 4294967296, активный swap 4194300 КиБ, только lo). Private cgroup внутри штатного Docker смонтирован ro. Это конкретный блокер A16 и замеров двух unit A17. Не использовать --privileged, SYS_ADMIN на уровне гостя или bind mount корневого cgroup для обхода.

Пока делегация не решена, можно провести отдельно 24 часа **повторяемых синтетических A–G с восстановлением** на том же коде. Это не F01, не эксплуатация, не проверка пары systemd и не полный A18: никакой реальный worker не запущен, очереди каждого теста новые, проверяется устойчивость повторяемого сквозного сценария. Никаких внешних вызовов: мок провайдеров и сеть none. Сценарий уже есть в test_personal_e2e.py, не дублировать его. Один контейнер, один тестовый процесс за раз. Пиковые замеры относятся к этому контейнеру, не к отдельным unit.

На основном ПК передать только четыре проверочных скрипта из закреплённого Git-коммита:

```bash
(
  set -euo pipefail
  VM="$HOME/Downloads/kf-systemd-lab"
  SSH=(ssh -F /dev/null -i "$VM/lab_ed25519" -o IdentitiesOnly=yes
    -o IdentityAgent=none -o StrictHostKeyChecking=yes
    -o UserKnownHostsFile="$VM/known_hosts" -p 22224 kf-lab@127.0.0.1)
  test "$("${SSH[@]}" hostname)" = kf-systemd-lab
  "${SSH[@]}" 'umask 077; mkdir -m 700 "$HOME/kf-a18-6b00962" "$HOME/kf-a18-6b00962/src"'
  git -C "$HOME/Downloads/kf-pilot" archive 6b00962 scripts/check_offline.sh scripts/check_limits.sh scripts/check_vps_stage.py scripts/observe_pilot.sh |
    "${SSH[@]}" 'tar -x -C "$HOME/kf-a18-6b00962/src"'
)
```

Войти в VM обычным SSH (раздел 2). Далее **только в госте**, создать образ с меткой ревизии без изменения слоёв исходников, выполнить существующие ворота (проверки текущего ID). Не обращаться к реестру для сборки. Образ без метки был проверен владельцем, но наблюдатель требует метку и новое локальное доказательство полного набора.

```bash
(
  set -euo pipefail
  umask 077
  test "$(hostname)" = kf-systemd-lab
  LAB="$HOME/kf-a18-6b00962"
  BASE=kf-pilot:6b00962
  IMAGE=kf-a18:6b00962
  SHA=6b00962d637f1c03dbde3487d29801668bc2de01
  cd "$LAB"
  test ! -e image.id
  sudo docker image inspect "$BASE" >/dev/null
  if sudo docker image inspect "$IMAGE" >/dev/null 2>&1; then echo 'Tag already exists; stop'; exit 1; fi
  printf 'FROM %s\nLABEL org.opencontainers.image.revision="%s"\n' "$BASE" "$SHA" |
    sudo env DOCKER_BUILDKIT=0 docker build --pull=false --network=none -t "$IMAGE" -
  test "$(sudo docker image inspect --format '{{json .RootFS.Layers}}' "$BASE")" = "$(sudo docker image inspect --format '{{json .RootFS.Layers}}' "$IMAGE")"
  printf '%s\n' "$SHA" > revision
  sudo docker image inspect --format '{{.Id}}' "$IMAGE" > image.id
  printf 'pending\n' > acceptance
  sudo env KF_TEST_IMAGE="$(cat image.id)" bash src/scripts/check_offline.sh 2>&1 | tee checks.log
  cp image.id acceptance
  echo ACCEPTANCE_PASS
)
```

При ACCEPTANCE_PASS запустить непрерывный синтетический прогон. Не запускать одновременно другие экземпляры приложения. Каталог instance одноразовый, тест очищает только собственный basetemp /kf/cycle. Если первый цикл не проходит, наблюдение не начинается. Не ослаблять read-only, лимиты или запрет сети ради прохождения.

```bash
(
  set -euo pipefail
  umask 077
  test "$(hostname)" = kf-systemd-lab
  LAB="$HOME/kf-a18-6b00962"
  NAME=kf-a18-repeat
  cd "$LAB"
  test "$(cat acceptance)" = "$(cat image.id)"
  mkdir -m 700 instance
  sudo docker run -d --init --name "$NAME" --restart=no --pull=never \
    --memory=2g --cpus=1 --memory-swap=6g --network=none --cgroupns=private \
    --read-only --cap-drop=ALL --security-opt=no-new-privileges \
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=128m,mode=1777 \
    --log-driver=local --log-opt max-size=5m --log-opt max-file=3 \
    --user "$(id -u):$(id -g)" --mount "type=bind,src=$LAB/instance,dst=/kf" \
    "$(cat image.id)" sh -ec '
      i=0
      while :; do
        i=$((i+1))
        printf "cycle_start=%s n=%s\n" "$(date -u +%FT%TZ)" "$i"
        python -m pytest -q -p no:cacheprovider --basetemp=/kf/cycle tests/unit/test_personal_e2e.py::test_a_to_g_cli_repeat_and_fenced_restore
        printf "cycle_pass=%s n=%s\n" "$(date -u +%FT%TZ)" "$i"
        sleep 300
      done'
  for attempt in {1..60}; do
    test "$(sudo docker inspect --format '{{.State.Running}}' "$NAME")" = true
    if sudo docker logs "$NAME" 2>&1 | grep -q '^cycle_pass='; then break; fi
    sleep 2
  done
  sudo docker logs --tail 8 "$NAME"
  sudo docker logs "$NAME" 2>&1 | grep '^cycle_pass=' >/dev/null
  sudo systemd-run --unit=kf-a18-observer --property=Type=exec \
    --setenv=LAB="$LAB" --setenv=NAME="$NAME" /bin/bash "$LAB/src/scripts/observe_pilot.sh"
  echo OBSERVATION_STARTED
)
```

Наблюдатель — отдельный временный служебный процесс **гостевой** systemd, а не тест двух unit внутри контейнера. Он использует существующий скрипт измерений для одного контейнера. SSH можно закрыть после OBSERVATION_STARTED; не выключать и не усыплять ПК или VM. Примерно через сутки (не раньше completed) в госте:

```bash
(
  set -euo pipefail
  LAB="$HOME/kf-a18-6b00962"
  sudo docker logs kf-a18-repeat > "$LAB/cycles.log" 2>&1
  sudo bash -c 'grep -hE "^(sample=|completed=|interrupted=)" "$1"/observation.*/resources.log' _ "$LAB" | tail -8
  grep -c '^cycle_pass=' "$LAB/cycles.log"
  sudo docker inspect --format '{{.State.Running}} {{.State.OOMKilled}} {{.RestartCount}} {{.State.StartedAt}}' kf-a18-repeat
  sudo bash -c 'grep -h "^completed=" "$1"/observation.*/resources.log' _ "$LAB"
  sudo docker stop kf-a18-repeat
)
```

Если completed отсутствует, контейнер не останавливается этим блоком: проверить сбой и не заявлять 24 часа. Сохранить журнал ресурсов и циклов, сверить интервалы, отсутствие пропущенных замеров и OOM. Не передавать ID образов и личные данные, достаточно очищенных логов. Успех не закрывает A16, A17 для systemd или реальную эксплуатацию.

### Проверка старта (перед выходом из SSH)

Владелец сообщил ACCEPTANCE_PASS и OBSERVATION_STARTED. Убедиться, что контейнер и наблюдатель остались активны, а в файле ресурсов есть первый sample. Команды только читают, не перезапускают часы.

```bash
LAB="$HOME/kf-a18-6b00962"
sudo systemctl is-active kf-a18-observer.service
sudo docker inspect --format '{{.State.Running}} {{.State.OOMKilled}} {{.RestartCount}}' kf-a18-repeat
sudo bash -c 'grep -hE "^(sample=|completed=|interrupted=)" "$1"/observation.*/resources.log' _ "$LAB" | tail -3
sudo docker logs --tail 8 kf-a18-repeat
```

Ожидается active, true false 0, sample и cycle_pass, без interrupted. Если наблюдатель завершился, не перезапускать вслепую: сохранить вывод и выяснить причину. При успехе можно закрыть SSH, но не выключать или усыплять ПК и VM.

### Возобновление после выключения ПК · 20.12.2026

Не создавать VM, диск, swap или образ повторно. Запустить существующие lab.qcow2 и seed.img той же командой QEMU из §1 (по желанию новые имена файлов serial log и pidfile, не повторять запуск одновременно). После SSH выполнить внутри гостя:

```bash
(
  set -euo pipefail
  test "$(hostname)" = kf-systemd-lab
  LAB="$HOME/kf-a18-6b00962"
  NAME=kf-a18-repeat
  cd "$LAB"
  sudo test -f /swap-kf-lab
  if ! swapon --show=NAME --noheadings | grep -Fxq /swap-kf-lab; then
    sudo swapon /swap-kf-lab
  fi
  swapon --show
  sudo systemctl is-active --quiet docker.service
  if sudo systemctl is-active --quiet kf-a18-observer.service; then
    echo 'Observer already active; do not restart'
    exit 1
  fi
  test "$(cat acceptance)" = "$(cat image.id)"
  test "$(sudo docker inspect --format '{{.Image}}' "$NAME")" = "$(cat image.id)"
  if test "$(sudo docker inspect --format '{{.State.Running}}' "$NAME")" != true; then
    sudo docker start "$NAME"
  fi
  START=$(sudo docker inspect --format '{{.State.StartedAt}}' "$NAME")
  printf '%s
' "$START" > resumed-container-start
  for attempt in {1..60}; do
    test "$(sudo docker inspect --format '{{.State.Running}}' "$NAME")" = true
    if sudo docker logs --since "$START" "$NAME" 2>&1 | grep -q '^cycle_pass='; then break; fi
    sleep 2
  done
  sudo docker logs --since "$START" --tail 8 "$NAME"
  sudo docker logs --since "$START" "$NAME" 2>&1 | grep '^cycle_pass=' >/dev/null
  sudo systemd-run --unit=kf-a18-observer --property=Type=exec     --setenv=LAB="$LAB" --setenv=NAME="$NAME" /bin/bash "$LAB/src/scripts/observe_pilot.sh"
  echo NEW_OBSERVATION_STARTED
)
```

Старые каталоги observation.* и логи не удалять. Новый отсчёт начинается с первого sample в новом каталоге. При завершении проверять только этот каталог; для циклов использовать docker logs --since "$(cat resumed-container-start)" kf-a18-repeat. Не складывать интервалы и не засчитывать старые циклы в новый интервал. Если команда завершилась ошибкой, сохранить вывод, не пересоздавать контейнер вслепую. Документ и STATE фиксируют перерыв, не сбрасывая T0 или срок проекта.
