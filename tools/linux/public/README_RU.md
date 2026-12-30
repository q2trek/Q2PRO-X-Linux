# Q2PRO-X 1.6.2 HF3 для Linux x86-64

[English](README.md) · [Скачать и установить](https://github.com/q2trek/Q2PRO-X-Linux/releases/tag/v1.6.2-hf3-linux.1)

Установите пакет для своего дистрибутива или распакуйте переносимую сборку
в новую папку. Игровые файлы понадобятся отдельно.

## Первый запуск

Создайте папку `~/q2prox-import/` и поместите в неё файлы из списка.
Не распаковывайте и не переименовывайте ZIP-архивы.

- `pak0.pak` из папки `baseq2` вашей копии Quake II.
  Для карт с `q2dm1` по `q2dm8` добавьте оттуда же `pak1.pak`.
- [HF5](https://github.com/Quake-Journey/Q2PRO-X-Source/releases/tag/resources-1.6-hf5) · `q2prox-1.6-hf5-runtime-resources.zip`
- [HF9](https://github.com/Quake-Journey/Q2PRO-X-Source/releases/tag/resources-1.6-hf9) · `q2prox-1.6-hf9-menu-weather-and-hdr.zip`

Если вы установили системный пакет, выполните команды без `sudo`.

```sh
q2prox --import "$HOME/q2prox-import"
q2prox
```

Для переносимой сборки выполните команды в папке, куда распаковали архив.

```sh
./q2prox --import "$HOME/q2prox-import"
./q2prox
```

При импорте `q2prox` проверит оба архива и скопирует файлы в ваш профиль.
Музыку из заставки он пропустит. Не передавайте другим свои файлы Quake II.

В следующий раз достаточно второй команды. Чтобы запустить выделенный
сервер, добавьте к ней `--server +map base1`.

Клиент и сервер используют общий профиль в `~/.local/share/q2prox/`.
Если в `XDG_DATA_HOME` указан абсолютный путь, профиль находится
в `$XDG_DATA_HOME/q2prox/`. Игровые файлы лежат в папке `baseq2/`
внутри профиля. Перед обновлением сохраните копию профиля.

Клиент воспроизводит музыку через FFmpeg. Голосовой чат LiveKit и локальные
боты в этой сборке отключены.

## Что нужно для переносимой сборки

Установите Python 3, видеодрайвер с поддержкой OpenGL, SDL2, libcurl,
libpng, zlib и OpenAL для звука. Если не хватает библиотек, выполните
команду для своего дистрибутива.

### Debian и Ubuntu

```sh
sudo apt-get install python3 libcurl4 libpng16-16 libsdl2-2.0-0 libopenal1
```

### Fedora

```sh
sudo dnf install python3 libpng sdl2-compat openal-soft
```

### Arch Linux

Команда также обновит установленные пакеты. Проверьте список перед подтверждением.

```sh
sudo pacman -Syu --needed python curl libpng sdl2-compat openal
```

## Исходники и лицензии

Текст GPL-2.0 находится в файле `LICENSE`. Лицензии библиотек лежат в папке `licenses/`.
Параметры сборки FFmpeg указаны в `licenses/ffmpeg/BUILD.txt`, исходники лежат в архиве
`third-party-sources/ffmpeg-8.1.1.tar.xz`. В файле `BUILD_INFO.txt` указан
коммит [исходников для Linux](https://github.com/q2trek/Q2PRO-X-Linux/tree/v1.6.2-hf3-linux.1).

This software is based in part on the work of the Independent JPEG Group.
