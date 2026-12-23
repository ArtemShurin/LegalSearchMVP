# -*- coding: utf-8 -*-
"""
Межпроцессный координатор скорости запросов к сайту — для H-DEV1.

Проблема:
литература по дизайну веб-краулеров описывает известный антипаттерн —
несколько параллельных процессов, каждый независимо соблюдающий СВОЮ
локальную паузу между запросами, не координируют общий бюджет запросов
к одному хосту. Реальная нагрузка, которую видит сайт, складывается от
ВСЕХ процессов одновременно — и не ограничена ни одним из них по
отдельности. Это, вероятно, и объясняет, почему даже N=2 оказался
нестабилен (10-11.11.2026), хотя раньше проходил без банов.

Решение: общий бюджет запросов в скользящем окне, видимый ВСЕМ
процессам через файл в %TEMP% (а не через память одного процесса —
процессы независимые, память не разделяют). Каждый процесс перед
реальным запросом к сайту вызывает wait_for_global_slot() — он либо
сразу разрешает продолжить (если бюджет не исчерпан), либо блокирует
(спит) до появления свободного слота.

НЕ протестировано на живом сайте — см. memory, живой тест отложен
до отдельного решения пользователя (риск бана). Эта версия проверена
только локально (test_rate_coordinator.py), без обращения к сайту.
"""
import json
import os
import time

TEMP_DIR = os.environ.get("TEMP", "C:/Windows/Temp")
STATE_PATH = os.path.join(TEMP_DIR, "kad_arbitr_global_rate.json")
LOCK_PATH = STATE_PATH + ".lock"
LOG_PATH = os.path.join(TEMP_DIR, "kad_arbitr_global_rate.log")

# Консервативный старт: не пытаемся угадать реальный потолок сайта сразу,
# а берём темп, который уже многократно подтверждён как безопасный для
# ОДНОГО процесса (эталон ~7.2-13.8с/дело соло, см. memory), — так что
# N параллельных процессов делят этот бюджет между собой, а не
# складывают нагрузку поверх него. Поднимать можно только после отдельной
# серии безопасных живых проверок, не вслепую.
#
# Переопределяется через переменную окружения KAD_RATE_LIMIT (запросов/60с) —
# чтобы менять бюджет между раундами тестирования без правки кода.
DEFAULT_MAX_REQUESTS_PER_WINDOW = int(os.environ.get("KAD_RATE_LIMIT", "6"))
DEFAULT_WINDOW_SECONDS = 60.0

_STALE_LOCK_SECONDS = 15.0  # если процесс упал, держа лок — не ждать вечно
_LOCK_RETRY_SLEEP = 0.05


def _log(msg: str) -> None:
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')}\t{os.getpid()}\t{msg}\n")
    except Exception:
        pass


def _acquire_lock(timeout: float = 30.0) -> bool:
    """Простой межпроцессный мьютекс через атомарное создание файла
    (O_CREAT|O_EXCL) — работает на Windows без доп. зависимостей."""
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_RDWR)
            os.close(fd)
            return True
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(LOCK_PATH)
                if age > _STALE_LOCK_SECONDS:
                    # Предполагаем, что держатель лока упал — забираем лок.
                    os.remove(LOCK_PATH)
                    continue
            except OSError:
                pass
            time.sleep(_LOCK_RETRY_SLEEP)
    return False


def _release_lock() -> None:
    try:
        os.remove(LOCK_PATH)
    except OSError:
        pass


def _read_state() -> list[float]:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return list(data.get("timestamps", []))
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def _write_state(timestamps: list[float]) -> None:
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"timestamps": timestamps}, f)


def wait_for_global_slot(
    max_requests: int = DEFAULT_MAX_REQUESTS_PER_WINDOW,
    window: float = DEFAULT_WINDOW_SECONDS,
    label: str = "",
) -> None:
    """
    Блокирует вызывающий процесс, пока не появится свободный слот в общем
    (межпроцессном) бюджете запросов. Вызывать НЕПОСРЕДСТВЕННО перед каждым
    реальным запросом к сайту (driver.get к kad.arbitr.ru/ras.arbitr.ru,
    скачивание PDF) — не раньше (иначе окно между проверкой и реальным
    запросом может исказить учёт).
    """
    while True:
        if not _acquire_lock():
            # Не удалось взять лок за разумное время — не блокируем работу
            # навечно, пропускаем проверку на этой итерации (лучше редкий
            # недоучёт, чем зависший процесс из-за потерянного лока).
            _log(f"WARN lock_timeout label={label!r}")
            return
        try:
            now = time.time()
            timestamps = [t for t in _read_state() if now - t < window]
            if len(timestamps) < max_requests:
                timestamps.append(now)
                _write_state(timestamps)
                _log(f"OK slot={len(timestamps)}/{max_requests} label={label!r}")
                return
            # Бюджет исчерпан — посчитать, сколько ждать до освобождения
            # самого старого слота в окне.
            wait_s = timestamps[0] + window - now + 0.1
        finally:
            _release_lock()
        _log(f"WAIT {wait_s:.1f}s label={label!r}")
        time.sleep(max(wait_s, 0.1))


def reset_global_state() -> None:
    """Для тестов/ручной отладки — очищает общий счётчик."""
    try:
        os.remove(STATE_PATH)
    except OSError:
        pass
