"""
Резолвер ASN (Autonomous System Number).

Получает анонсированные IPv4-префиксы для ASN через RIPE NCC Stat API.
В качестве резервного источника (fallback) используется парсинг bgp.he.net,
если RIPE API недоступен или возвращает ошибки.
"""

import logging
import re
import threading
import time
from ipaddress import IPv4Network

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)

# URL API для получения префиксов ASN
RIPE_API_URL = "https://stat.ripe.net/data/announced-prefixes/data.json?resource=AS{asn}"
HE_BGP_URL = "https://bgp.he.net/AS{asn}#_prefixes4"

# CIDR как текст HTML-элемента (<td>1.2.3.0/24</td>), а не внутри href="/net/1.2.3.0/24"
CIDR_TEXT_RE = re.compile(r">\s*(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}/\d{1,2})\s*<")

# Если RIPE столько секунд отвечает только сбоями, идём сразу на bgp.he.net: зависший RIPE держит поток
# ~2 минуты на каждый ASN. Считаем время, а не число сбоев: при коротком обрыве они копятся за секунды,
# а bgp.he.net отдаёт и устаревшие префиксы.
RIPE_OUTAGE_SECONDS = 60.0

# Временная метка последнего запроса к API (используется для ограничения скорости)
_last_request_time = 0.0
_rate_limit_lock = threading.Lock()


def _create_session_with_retries() -> requests.Session:
    """Создает requests.Session с автоматическим retry для сетевых сбоев.

    Выполняет до трёх повторных запросов (до четырёх суммарных попыток)
    с exponential backoff при:
    - 429 (Too Many Requests)
    - 500, 502, 503, 504 (Server errors)

    Retry-After соблюдается, но не дольше минуты: по умолчанию urllib3 ждал бы до 6 часов.
    """
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/html, */*",
        }
    )

    # Настройка retry стратегии
    retry_strategy = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
        retry_after_max=60,
    )

    adapter = HTTPAdapter(max_retries=retry_strategy)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    return session


# Переиспользование соединения для производительности (с retry логикой)
_session = _create_session_with_retries()


def _rate_limit(min_interval: float) -> None:
    """Обеспечивает минимальный интервал между последовательными запросами к API."""
    global _last_request_time
    # Ожидание под блокировкой: потоки стартуют по очереди, а сами запросы идут параллельно.
    with _rate_limit_lock:
        elapsed = time.monotonic() - _last_request_time
        if _last_request_time > 0 and elapsed < min_interval:
            time.sleep(min_interval - elapsed)
        _last_request_time = time.monotonic()


def is_valid_prefix(net: IPv4Network) -> bool:
    """Проверяет валидность IPv4-префикса из BGP или DNS (/32).

    Исключает:
    - Default route (0.0.0.0/0) и чрезмерно широкие суперсети (маска < 8)
    - Неопределенные адреса (0.0.0.0/8)
    - Loopback адреса (127.0.0.0/8)
    - Multicast / Class E (>= 224.0.0.0/4)
    """
    if net.prefixlen < 8:
        return False
    if net.is_unspecified or net.is_loopback or net.is_multicast or net.is_reserved:
        return False
    return not str(net.network_address).startswith("0.")


def _parse_prefix(text: str) -> IPv4Network | None:
    """Префикс из текста источника, биты хоста обнуляются; None — IPv6, мусор или отсеянный is_valid_prefix."""
    try:
        net = IPv4Network(text, strict=False)
    except ValueError:
        return None
    return net if is_valid_prefix(net) else None


def parse_ripe_prefixes(data: object) -> list[IPv4Network] | None:
    """Достаёт валидные IPv4-префиксы из JSON RIPE announced-prefixes; None — в ответе нет списка prefixes."""
    data_section = data.get("data") if isinstance(data, dict) else None
    entries = data_section.get("prefixes") if isinstance(data_section, dict) else None
    if not isinstance(entries, list):
        return None
    prefixes: list[IPv4Network] = []
    for entry in entries:
        prefix = entry.get("prefix") if isinstance(entry, dict) else None
        # Только строки: IPv4Network(int) молча превратил бы число в адрес /32.
        net = _parse_prefix(prefix) if isinstance(prefix, str) else None
        if net is not None:
            prefixes.append(net)
    return prefixes


class ASNResolver:
    """Резолвер ASN с поддержкой RIPE NCC Stat API и fallback на bgp.he.net."""

    def __init__(
        self,
        session: requests.Session | None = None,
        default_timeout: int = 30,
        rate_limit_interval: float = 0.25,
    ) -> None:
        self.session = session if session is not None else _session
        self.default_timeout = default_timeout
        self.rate_limit_interval = rate_limit_interval
        self._ripe_lock = threading.Lock()
        self._ripe_failing_since: float | None = None
        self._ripe_down = False

    def get_prefixes_ripe(self, asn: int) -> list[IPv4Network] | None:
        """Получает анонсированные IPv4-префиксы из RIPE NCC Stat API (None — сбой, нужен fallback)."""
        _rate_limit(self.rate_limit_interval)
        try:
            resp = self.session.get(RIPE_API_URL.format(asn=asn), timeout=self.default_timeout)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.warning("RIPE API failed for AS%s: %s", asn, e)
            return None

        prefixes = parse_ripe_prefixes(data)
        if prefixes is None:
            logger.warning("RIPE API returned malformed data for AS%s", asn)
        else:
            logger.debug("RIPE API AS%s: found %d IPv4 prefixes", asn, len(prefixes))
        return prefixes

    def get_prefixes_he(self, asn: int) -> list[IPv4Network]:
        """Парсит анонсированные IPv4-префиксы с bgp.he.net (резервный источник)."""
        _rate_limit(1.0)  # Обычный сайт, а не API: не чаще раза в секунду.
        try:
            resp = self.session.get(HE_BGP_URL.format(asn=asn), timeout=self.default_timeout)
            resp.raise_for_status()
        except Exception as e:
            logger.error("bgp.he.net request failed for AS%s: %s", asn, e)
            return []

        # Только таблица IPv4-префиксов: в остальных (пиры, IX) чужие сети.
        html = resp.text
        start = html.find("table_prefixes4")
        if start == -1:
            logger.error("bgp.he.net page for AS%s has no IPv4 prefix table", asn)
            return []
        end = html.find("</table>", start)
        html = html[start : end if end != -1 else len(html)]

        nets = (_parse_prefix(text) for text in dict.fromkeys(CIDR_TEXT_RE.findall(html)))
        prefixes = [net for net in nets if net is not None]

        logger.debug("bgp.he.net AS%s: found %d IPv4 prefixes", asn, len(prefixes))
        return prefixes

    def _track_ripe(self, ok: bool) -> None:
        """Отключает RIPE после RIPE_OUTAGE_SECONDS без единого успеха; любой успех включает его снова."""
        with self._ripe_lock:
            if ok:
                self._ripe_failing_since = None
                self._ripe_down = False
                return
            now = time.monotonic()
            if self._ripe_failing_since is None:
                self._ripe_failing_since = now
            elif not self._ripe_down and now - self._ripe_failing_since >= RIPE_OUTAGE_SECONDS:
                self._ripe_down = True
                logger.warning("RIPE API has been failing for over %.0f s, using bgp.he.net", RIPE_OUTAGE_SECONDS)

    def resolve(self, asn: int) -> list[IPv4Network]:
        """Получает все IPv4-префиксы для ASN (сначала RIPE, при его сбое — bgp.he.net)."""
        if not self._ripe_down:
            prefixes = self.get_prefixes_ripe(asn)
            self._track_ripe(ok=prefixes is not None)
            # Пустой ответ RIPE — ASN ничего не анонсирует; bgp.he.net тогда отдаёт устаревшие префиксы
            if prefixes is not None:
                return prefixes

        logger.info("Falling back to bgp.he.net for AS%s", asn)
        return self.get_prefixes_he(asn)


_default_asn_resolver = ASNResolver()


def resolve_asn(asn: int) -> list[IPv4Network]:
    """Резолвит ASN общим экземпляром ASNResolver (общая сессия и rate limit)."""
    return _default_asn_resolver.resolve(asn)
