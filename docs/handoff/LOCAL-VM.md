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
