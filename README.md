# PNETLab MCP Server

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![MCP](https://img.shields.io/badge/MCP-compatible-6E56CF.svg)](https://modelcontextprotocol.io)
[![Status: Alpha](https://img.shields.io/badge/status-alpha-orange.svg)](#статус-проекта)

MCP-сервер, который даёт LLM-агенту (Claude и т.п.) программное управление лабораторией [PNETLab](https://pnetlab.com): создание топологий, соединение узлов, заливка конфигов, запуск/остановка, а также чтение и управление живой консолью узла — вплоть до GUI (клавиатура, мышь, скриншоты) через Guacamole-туннель.

Это форк [`eveng-mcp-server`](https://github.com/axiom-works-ai/eveng-mcp-server) с тем же набором инструментов, но клиент говорит на **сессионном API PNETLab**, а не на путь-адресуемом REST API EVE-NG — стоковый EVE-NG MCP-сервер против PNETLab не работает. Проверено на **PNETLab 5.3.x**.

---

## Возможности

- **32 инструмента**, покрывающих полный цикл: лабы (создание/клонирование/переименование/перенос/удаление), папки, образы, узлы, связи, конфиги, живая консоль (чтение **и** запись), backup/restore (`.zip`), управление запущенной лабой.
- **Автопривязка к лабе** — каждый инструмент принимает `lab_path` и сам открывает нужную сессию.
- **Трансляция IOL-интерфейсов** — `e0/0`/`e0/1` автоматически конвертируется в индексы PNETLab `0/16/32/48`.
- **Инъекция startup-config** — узлы создаются с уже включёнными конфигами, `push_config` подхватывается при загрузке.
- **Живая консоль** через Guacamole WebSocket-туннель — для того, чего не умеет startup-config (IP на VPCS, dot1Q-сабинтерфейсы, живой `write mem`).
- **GUI-узлы** (Windows/Linux desktop): `mouse_click` двигает мышь/кликает/скроллит по пиксельным координатам и по умолчанию сразу возвращает скриншот результата в том же туннельном соединении — не нужен отдельный вызов `read_console` для проверки.
- **Устойчивость к обрыву сессии** — при однократном разрешённом соединении к консоли сервер переавторизуется и повторяет попытку с бэкоффом.

---

## Требования

- **Python 3.10+**
- Доступный сервер **PNETLab** (проверено на 5.3.x) и учётная запись.
- Пакеты ставятся автоматически: `mcp`, `httpx`, `pydantic`, `websockets`, `pillow` (последние два — только для консольных инструментов).
- MCP-клиент: [Claude Code](https://docs.claude.com/en/docs/claude-code), Claude Desktop или любой другой MCP-хост.

> **Заведите отдельный аккаунт для MCP.** PNETLab допускает только одну активную сессию на аккаунт — если сервер логинится тем же пользователем, что и твой браузер, они будут постоянно выбивать друг друга. Создай отдельный локальный аккаунт с правами admin (например `mcp-user`).

---

## Установка

```bash
git clone https://github.com/<your-username>/pnetlab-mcp-server.git
cd pnetlab-mcp-server

python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\Activate.ps1

pip install -e .
```

Для разработки (pytest, ruff, respx):

```bash
pip install -e ".[dev]"
```

Сервер общается по MCP через **stdio**; обычно его запускает MCP-клиент, но можно и вручную:

```bash
python -m pnetlab_mcp_server
```

---

## Конфигурация

Скопируй `.env.example` и заполни:

| Переменная              | По умолчанию              | Описание                                                              |
| ------------------------ | -------------------------- | ----------------------------------------------------------------------- |
| `PNETLAB_HOST`           | `https://pnetlab.example`  | Базовый URL сервера PNETLab.                                            |
| `PNETLAB_USERNAME`       | `admin`                    | Логин (лучше отдельный `mcp-user`).                                    |
| `PNETLAB_PASSWORD`       | `pnet`                     | Пароль (отправляется как есть на offline-эндпоинт).                    |
| `PNETLAB_VERIFY_SSL`     | `true`                     | `false` — отключить проверку TLS (self-signed сертификаты).            |
| `PNETLAB_HTML_CONSOLE`   | `1`                        | `1` — HTML5-консоль, `0` — нативная; влияет на формат ссылки консоли.  |

---

## Регистрация в MCP-клиенте

### Claude Code (CLI)

```bash
claude mcp add pnetlab \
  --env PNETLAB_HOST=https://pnetlab.example \
  --env PNETLAB_USERNAME=mcp-user \
  --env PNETLAB_PASSWORD=pnet \
  -- python -m pnetlab_mcp_server
```

Если модуль не виден в глобальном `PATH`, укажи python из `.venv` (`.../.venv/bin/python`).

### Claude Desktop / общий MCP-конфиг

```json
{
  "mcpServers": {
    "pnetlab": {
      "command": "python",
      "args": ["-m", "pnetlab_mcp_server"],
      "env": {
        "PNETLAB_HOST": "https://pnetlab.example",
        "PNETLAB_USERNAME": "mcp-user",
        "PNETLAB_PASSWORD": "pnet",
        "PNETLAB_VERIFY_SSL": "true"
      }
    }
  }
}
```

---

## Инструменты (по группам)

- **Лабы**: `create_lab`, `delete_lab`, `rename_lab`, `clone_lab`, `move_lab`, `open_lab`, `get_lab`, `list_labs`, `list_running_labs`, `upload_lab`, `download_lab`
- **Папки**: `create_folder`, `delete_folder`
- **Узлы**: `add_node`, `delete_node`, `wipe_node`, `start_node`, `stop_node`, `start_all`, `stop_all`, `get_node_status`, `list_images`, `get_template_options`
- **Топология**: `connect_nodes`, `disconnect_nodes`
- **Конфиги**: `get_node_config`, `push_config`, `export_config`
- **Живая консоль / GUI**: `send_console`, `read_console`, `mouse_click`
- **Прочее**: `stop_lab`

Полное описание параметров каждого — в docstring/`description` соответствующего `@mcp.tool` в [`server.py`](src/pnetlab_mcp_server/server.py).

---

## Особенности и грабли

- PNETLab держит **одну сессию на аккаунт** — открытие лабы вытесняет другие сессии этого пользователя.
- Консоль узла (`send_console`/`read_console`/`mouse_click`) допускает **одно соединение одновременно** — закрой вкладку консоли в браузере перед вызовом; при конфликте сервер сам ретраит с бэкоффом.
- `send_console`/`mouse_click` — это ввод вслепую (без чтения вывода на лету); проверяй результат через `read_console` (или встроенный автозахват скриншота в `mouse_click`) либо `export_config`/`get_node_config`.
- Не соединяй узлы после их редактирования — сначала собери топологию, потом стартуй.
- Логины/пароли образов, используемых в лабах, держи в локальном `CREDENTIALS.md` (в `.gitignore`, не коммитится) — не публикуй их в README или коммитах.

---

## Статус проекта

Альфа. Проверено вручную на живом PNETLab 5.3.x; автоматических unit-тестов, не требующих подключения к серверу, пока нет.

## Лицензия

[Apache-2.0](LICENSE). Форк [`eveng-mcp-server`](https://github.com/axiom-works-ai/eveng-mcp-server).
