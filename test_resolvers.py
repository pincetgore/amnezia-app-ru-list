"""
Unit-тесты для resolvers (ASN и DNS) с использованием мокирования.

Тесты проверяют:
- Корректность парсинга ответов RIPE API
- Fallback на bgp.he.net
- Обработка ошибок при резолвинге DNS
- Корректность создания /32 сетей для IP адресов
"""

import time
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Network
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import dns.exception
import dns.resolver
import pytest
import requests
from requests.adapters import HTTPAdapter

import resolvers.asn as asn_module
from core.models import DEFAULT_NAMESERVERS
from resolvers.asn import RIPE_OUTAGE_SECONDS, ASNResolver, _rate_limit, is_valid_prefix, resolve_asn
from resolvers.dns import ECS_CLIENT_SUBNET, DNSResolver, _resolve_single_domain


class _DummyRdata:
    """Простой эмулятор DNS rdata объекта для тестирования."""

    def __init__(self, address: str) -> None:
        self.address = address

    def __str__(self) -> str:
        return self.address


@pytest.fixture(autouse=True)
def mock_rate_limit():
    """Предотвращает искусственные задержки (sleep) во время тестирования."""
    with patch("resolvers.asn._rate_limit", return_value=None) as mock:
        yield mock


def _resolver(response=None, error=None) -> ASNResolver:
    """ASNResolver с фейковой HTTP-сессией."""
    session = MagicMock()
    if error is not None:
        session.get.side_effect = error
    else:
        session.get.return_value = response
    return ASNResolver(session=session)


class TestASNResolver:
    """Тесты для ASN резолвера."""

    def test_get_prefixes_ripe_success(self):
        """Проверяет успешное получение префиксов из RIPE API."""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "data": {
                "prefixes": [
                    {"prefix": "1.2.3.0/24"},
                    {"prefix": "4.5.6.0/24"},
                    {"prefix": "0.0.0.0/0"},  # Default route - должно пропуститься
                    {"prefix": "0.0.0.0/8"},  # Unspecified / broad - должно пропуститься
                    {"prefix": "2001:db8::/32"},  # IPv6 - должно пропуститься
                    {"prefix": 16843009},  # Число, а не строка: IPv4Network превратил бы его в 1.1.1.1/32
                    "1.1.1.0/24",  # Запись не словарь
                ]
            }
        }

        resolver = _resolver(mock_response)
        result = resolver.get_prefixes_ripe(12389)

        cast(MagicMock, resolver.session.get).assert_called_once_with(
            "https://stat.ripe.net/data/announced-prefixes/data.json?resource=AS12389", timeout=30
        )
        assert result is not None
        assert len(result) == 2
        assert IPv4Network("1.2.3.0/24") in result
        assert IPv4Network("4.5.6.0/24") in result
        assert IPv4Network("0.0.0.0/0") not in result

    def test_get_prefixes_ripe_keeps_prefixes_after_bad_entries(self):
        """Мусор в начале списка не обрывает разбор; биты хоста обнуляются, префикс не теряется."""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "data": {"prefixes": [{"prefix": 16843009}, {"prefix": "2001:db8::/32"}, {"prefix": "1.2.3.4/24"}]}
        }

        assert _resolver(mock_response).get_prefixes_ripe(12389) == [IPv4Network("1.2.3.0/24")]

    def test_get_prefixes_ripe_empty_data(self):
        """Проверяет обработку пустого ответа от RIPE."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"data": {"prefixes": []}}

        result = _resolver(mock_response).get_prefixes_ripe(12389)

        assert result == []

    def test_get_prefixes_ripe_network_error(self):
        """Проверяет обработку сетевой ошибки - возвращает None для fallback."""
        result = _resolver(error=requests.RequestException("Network error")).get_prefixes_ripe(12389)

        # После всех retry попыток должен вернуться None
        assert result is None

    @pytest.mark.parametrize("payload", [{"data": None}, {"data": {}}, {"data": {"prefixes": None}}, []])
    def test_get_prefixes_ripe_malformed_data(self, payload):
        """Ответ RIPE без списка префиксов — сбой (None для fallback), а не «ASN пуст»."""
        mock_response = MagicMock()
        mock_response.json.return_value = payload

        result = _resolver(mock_response).get_prefixes_ripe(12389)

        assert result is None

    def test_get_prefixes_ripe_json_decode_error_returns_none(self):
        """Проверяет обработку некорректного JSON от RIPE (возвращает None для fallback)."""
        mock_response = MagicMock()
        mock_response.json.side_effect = ValueError("Invalid JSON")

        result = _resolver(mock_response).get_prefixes_ripe(12389)

        assert result is None

    def test_get_prefixes_he_success(self):
        """Проверяет успешный парсинг bgp.he.net с фильтрацией 0.0.0.0/0 и дедупликацией."""
        mock_response = MagicMock()
        mock_response.text = """
            <table id="table_prefixes4">
                <tr><td>0.0.0.0/0</td></tr>
                <tr><td><a href="/net/1.2.3.0/24">1.2.3.0/24</a></td></tr>
                <tr><td><a href="/net/1.2.3.0/24">1.2.3.0/24</a></td></tr>
                <tr><td>2001:db8::/32</td></tr>
                <tr><td>4.5.6.0/24</td></tr>
            </table>
        """

        resolver = _resolver(mock_response)
        result = resolver.get_prefixes_he(12389)

        cast(MagicMock, resolver.session.get).assert_called_once_with(
            "https://bgp.he.net/AS12389#_prefixes4", timeout=30
        )
        assert len(result) == 2
        assert IPv4Network("1.2.3.0/24") in result
        assert IPv4Network("4.5.6.0/24") in result
        assert IPv4Network("0.0.0.0/0") not in result

    def test_get_prefixes_he_ignores_unrelated_tables(self):
        """Проверяет, что префиксы из других таблиц (peers/IXP) игнорируются при наличии table_prefixes4."""
        mock_response = MagicMock()
        mock_response.text = """
            <table id="table_peers">
                <tr><td><a href="/net/8.8.8.0/24">8.8.8.0/24</a></td></tr>
            </table>
            <table id='table_prefixes4' class='sortable w100p hidden'>
                <tr><td class='nowrap'>
                    <a href="/net/1.2.3.0/24">1.2.3.0/24</a>
                </td></tr>
            </table>
            <table id="table_ix">
                <tr><td><a href="/net/9.9.9.0/24">9.9.9.0/24</a></td></tr>
            </table>
        """

        result = _resolver(mock_response).get_prefixes_he(12389)

        assert result == [IPv4Network("1.2.3.0/24")]

    def test_get_prefixes_he_skips_bad_cidr_and_clears_host_bits(self):
        """Невозможный адрес пропускается, следующий префикс с битами хоста приводится к сети."""
        mock_response = MagicMock()
        mock_response.text = (
            '<table id="table_prefixes4"><tr><td>999.1.1.1/24</td></tr><tr><td>1.2.3.4/24</td></tr></table>'
        )

        assert _resolver(mock_response).get_prefixes_he(12389) == [IPv4Network("1.2.3.0/24")]

    def test_get_prefixes_he_without_prefix_table_returns_nothing(self):
        """Без таблицы IPv4-префиксов чужие сети из других таблиц не берутся."""
        mock_response = MagicMock()
        mock_response.text = '<table id="table_peers"><tr><td>8.8.8.0/24</td></tr></table>'

        assert _resolver(mock_response).get_prefixes_he(12389) == []

    def test_get_prefixes_he_error(self):
        """Проверяет обработку ошибки при запросе к bgp.he.net."""
        result = _resolver(error=requests.RequestException("Network error")).get_prefixes_he(12389)

        assert result == []

    def test_resolve_asn_uses_ripe_first(self):
        """Проверяет приоритет RIPE над bgp.he.net."""
        mock_ripe = [IPv4Network("1.2.3.0/24")]

        with (
            patch.object(ASNResolver, "get_prefixes_ripe", return_value=mock_ripe) as mock_ripe_func,
            patch.object(ASNResolver, "get_prefixes_he") as mock_he_func,
        ):
            result = resolve_asn(12389)

            assert result == mock_ripe
            mock_ripe_func.assert_called_once_with(12389)
            mock_he_func.assert_not_called()

    def test_resolve_asn_fallback_to_he(self):
        """Проверяет fallback на bgp.he.net при сбое RIPE (None)."""
        mock_he = [IPv4Network("4.5.6.0/24")]

        with (
            patch.object(ASNResolver, "get_prefixes_ripe", return_value=None),
            patch.object(ASNResolver, "get_prefixes_he", return_value=mock_he) as mock_he_func,
        ):
            result = resolve_asn(12389)

            assert result == mock_he
            mock_he_func.assert_called_once_with(12389)

    def test_resolve_asn_no_fallback_on_empty_ripe(self):
        """Пустой список от RIPE — ASN ничего не анонсирует, bgp.he.net не запрашивается."""
        with (
            patch.object(ASNResolver, "get_prefixes_ripe", return_value=[]),
            patch.object(ASNResolver, "get_prefixes_he") as mock_he_func,
        ):
            result = resolve_asn(33844)

            assert result == []
            mock_he_func.assert_not_called()

    @staticmethod
    def _resolve_with_clock(monkeypatch, ripe_answers, seconds_per_request) -> tuple[int, int]:
        """Резолвит по ASN на каждый ответ RIPE; возвращает число запросов к RIPE и к bgp.he.net."""
        now = [0.0]
        answers = iter(ripe_answers)

        def ripe(_asn):
            now[0] += seconds_per_request
            return next(answers)

        monkeypatch.setattr(asn_module, "time", SimpleNamespace(monotonic=lambda: now[0]))
        resolver = ASNResolver(session=MagicMock())
        with (
            patch.object(resolver, "get_prefixes_ripe", side_effect=ripe) as ripe_mock,
            patch.object(resolver, "get_prefixes_he", return_value=[]) as he_mock,
        ):
            for asn in range(1, len(ripe_answers) + 1):
                resolver.resolve(asn)
        return ripe_mock.call_count, he_mock.call_count

    def test_resolve_stops_asking_ripe_after_long_outage(self, monkeypatch):
        """RIPE лежит минуту (сбои на 20, 40, 60 и 80-й секунде): остальные ASN идут сразу на bgp.he.net."""
        assert self._resolve_with_clock(monkeypatch, [None] * 7, RIPE_OUTAGE_SECONDS / 3) == (4, 7)

    def test_resolve_returns_to_ripe_after_short_outage(self, monkeypatch):
        """Много сбоев подряд за короткое время не отключают RIPE: после восстановления спрашиваем его."""
        answers = [None] * 15 + [[]] * 5
        assert self._resolve_with_clock(monkeypatch, answers, 3) == (20, 15)

    def test_resolve_success_restarts_outage_timer(self, monkeypatch):
        """Успешный ответ, даже пустой, обнуляет отсчёт: два коротких сбоя не складываются в один долгий."""
        answers = ([None] * 3 + [[]]) * 2
        assert self._resolve_with_clock(monkeypatch, answers, RIPE_OUTAGE_SECONDS * 0.4) == (8, 6)

    def test_http_error_status_is_failure_even_with_valid_body(self):
        """Ответ 4xx с похожим на правду телом — сбой источника, а не данные."""
        response = MagicMock()
        response.raise_for_status.side_effect = requests.HTTPError("403")
        response.json.return_value = {"data": {"prefixes": [{"prefix": "1.2.3.0/24"}]}}
        response.text = '<table id="table_prefixes4"><tr><td>1.2.3.0/24</td></tr></table>'

        assert _resolver(response).get_prefixes_ripe(12389) is None
        assert _resolver(response).get_prefixes_he(12389) == []

    def test_every_source_is_rate_limited(self, mock_rate_limit):
        resolver = _resolver(error=requests.RequestException("down"))
        resolver.get_prefixes_ripe(1)
        resolver.get_prefixes_he(1)

        assert [call.args for call in mock_rate_limit.call_args_list] == [(0.25,), (1.0,)]

    def test_shared_session_retries_https_with_bounded_wait(self):
        """Повторы действуют для https, а Retry-After не может остановить поток на часы."""
        retries = cast(HTTPAdapter, asn_module._session.get_adapter(asn_module.RIPE_API_URL)).max_retries

        assert retries.total == 3
        assert {429, 503} <= set(retries.status_forcelist)
        assert retries.retry_after_max == 60


class TestDNSResolver:
    """Тесты для DNS резолвера."""

    def test_dns_resolver_uses_default_nameservers(self):
        """Проверяет, что DNSResolver использует DEFAULT_NAMESERVERS по умолчанию."""
        resolver = DNSResolver()
        assert resolver.nameservers == DEFAULT_NAMESERVERS

    def test_resolve_single_domain_nxdomain_is_warning(self):
        """NXDOMAIN не должен молча исключаться из отчёта об ошибках."""
        mock_resolver = MagicMock()
        mock_resolver.resolve.side_effect = dns.resolver.NXDOMAIN()

        networks, warning = _resolve_single_domain("missing.example", mock_resolver)

        assert networks == []
        assert warning == "missing.example"

    @pytest.mark.parametrize(
        "error",
        [dns.resolver.NoAnswer(), dns.resolver.NoNameservers(), dns.exception.Timeout(), RuntimeError("boom")],
    )
    def test_resolve_single_domain_any_lookup_error_is_warning(self, error):
        """Любой сбой запроса — предупреждение с доменом, а не исключение и не пустой успех."""
        mock_resolver = MagicMock()
        mock_resolver.resolve.side_effect = error

        assert _resolve_single_domain("example.com", mock_resolver) == ([], "example.com")

    def test_resolve_single_domain_unencodable_name_is_warning(self):
        """Имя, которое нельзя перевести в punycode (метка длиннее 63 символов), не отправляется в DNS."""
        mock_resolver = MagicMock()
        mock_resolver.resolve.return_value = [_DummyRdata("1.2.3.4")]
        domain = "д" * 64 + ".рф"

        assert _resolve_single_domain(domain, mock_resolver) == ([], domain)
        mock_resolver.resolve.assert_not_called()

    def test_resolve_single_domain_multiple_ips(self):
        """Проверяет резолвинг домена с несколькими A-записями."""
        mock_resolver = MagicMock()
        mock_resolver.resolve.return_value = [_DummyRdata("1.2.3.4"), _DummyRdata("5.6.7.8")]

        networks, warning = _resolve_single_domain("example.com", mock_resolver)

        assert len(networks) == 2
        assert IPv4Network("1.2.3.4/32") in networks
        assert IPv4Network("5.6.7.8/32") in networks
        assert warning is None

    def test_resolve_single_domain_filters_sinkholed_and_loopback_ips(self):
        """Проверяет, что 0.0.0.0, 127.0.0.1 и multicast фильтруются при резолвинге."""
        mock_resolver = MagicMock()
        mock_resolver.resolve.return_value = [
            _DummyRdata("93.184.216.34"),
            _DummyRdata("0.0.0.0"),
            _DummyRdata("127.0.0.1"),
            _DummyRdata("224.0.0.1"),
        ]

        networks, warning = _resolve_single_domain("example.com", mock_resolver)

        assert len(networks) == 1
        assert IPv4Network("93.184.216.34/32") in networks
        assert warning is None

    def test_resolve_single_domain_only_sinkholed_ips_is_warning(self):
        """Домен, вернувший только отброшенные адреса (0.0.0.0 / 127.0.0.1), считается неуспешным."""
        mock_resolver = MagicMock()
        mock_resolver.resolve.return_value = [_DummyRdata("0.0.0.0"), _DummyRdata("127.0.0.1")]

        assert _resolve_single_domain("sinkholed.example", mock_resolver) == ([], "sinkholed.example")

    def test_is_valid_prefix_for_dns_addresses(self):
        """Общий фильтр is_valid_prefix отсеивает sinkhole/loopback/multicast/Class E и для /32 из DNS."""
        assert is_valid_prefix(IPv4Network("93.184.216.34/32")) is True
        assert is_valid_prefix(IPv4Network("0.0.0.0/32")) is False
        assert is_valid_prefix(IPv4Network("127.0.0.1/32")) is False
        assert is_valid_prefix(IPv4Network("224.0.0.1/32")) is False
        assert is_valid_prefix(IPv4Network("240.0.0.0/24")) is False
        assert is_valid_prefix(IPv4Network("240.0.0.1/32")) is False
        assert is_valid_prefix(IPv4Network("255.255.255.255/32")) is False
        assert is_valid_prefix(IPv4Network("0.1.2.3/32")) is False

    def test_is_valid_prefix_rejects_supernets_wider_than_slash8(self):
        assert is_valid_prefix(IPv4Network("8.0.0.0/8")) is True
        assert is_valid_prefix(IPv4Network("8.0.0.0/7")) is False

    def test_resolver_uses_configured_nameservers_and_timeouts(self):
        """Каждый Resolver создаётся с настроенными серверами и таймаутом на сервер."""
        resolver = DNSResolver(nameservers=["8.8.8.8", "1.1.1.1"], timeout=4.0)._create_resolver()

        assert resolver.nameservers == ["8.8.8.8", "1.1.1.1"]
        assert resolver.timeout == 2.0
        assert resolver.lifetime == 4.0
        assert resolver.edns == 0
        assert [o.to_text() for o in resolver.ednsoptions or []] == [f"ECS {ECS_CLIENT_SUBNET}/24 scope/0"]

    def test_resolve_deduplicates_and_maps_each_domain(self):
        """Повторяющиеся домены резолвятся один раз; результат — словарь по доменам."""
        calls = []

        def fake_single(domain, _resolver):
            calls.append(domain)
            return ([IPv4Network("1.2.3.4/32")], None) if domain == "ok.ru" else ([], domain)

        with patch("resolvers.dns._resolve_single_domain", side_effect=fake_single):
            result = DNSResolver().resolve(["ok.ru", "bad.ru", "ok.ru"])

        assert sorted(calls) == ["bad.ru", "ok.ru"]
        assert result == {"ok.ru": ([IPv4Network("1.2.3.4/32")], None), "bad.ru": ([], "bad.ru")}

    def test_resolve_empty_list(self):
        assert DNSResolver().resolve([]) == {}

    @pytest.mark.parametrize(
        "kwargs",
        [{"nameservers": []}, {"timeout": 0}, {"max_workers": 0}],
    )
    def test_resolver_rejects_invalid_settings(self, kwargs):
        """Пустые и нулевые параметры не подменяются значениями по умолчанию."""
        with pytest.raises(ValueError):
            DNSResolver(**kwargs)

    def test_resolve_single_domain_idn_punycode(self):
        """Проверяет преобразование кириллического домена в punycode при DNS-запросе."""
        mock_resolver = MagicMock()
        mock_resolver.resolve.return_value = [_DummyRdata("1.2.3.4")]

        networks, warning = _resolve_single_domain("тест.рф", mock_resolver)

        assert len(networks) == 1
        assert IPv4Network("1.2.3.4/32") in networks
        assert warning is None
        mock_resolver.resolve.assert_called_once_with("xn--e1aybc.xn--p1ai", "A")

    def test_resolve_limits_workers_to_domain_count(self):
        """Проверяет оптимизацию: число воркеров ограничивается числом доменов."""
        import concurrent.futures

        with (
            patch(
                "resolvers.dns.concurrent.futures.ThreadPoolExecutor", wraps=concurrent.futures.ThreadPoolExecutor
            ) as mock_executor_cls,
            patch("resolvers.dns._resolve_single_domain", return_value=([], None)),
        ):
            DNSResolver(timeout=20, max_workers=30).resolve(["a.com", "b.com"])
            mock_executor_cls.assert_called_with(max_workers=2)


def test_rate_limit_waits_out_the_rest_of_the_interval(monkeypatch):
    """Первый запрос не ждёт, даже если часы только запустились; следующий ждёт лишь остаток интервала."""
    clock = iter([0.5, 0.5, 0.8, 1.5])
    sleeps: list[float] = []
    monkeypatch.setattr(asn_module, "_last_request_time", 0.0)
    monkeypatch.setattr(asn_module, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=sleeps.append))

    _rate_limit(1.0)
    _rate_limit(1.0)

    assert sleeps == [pytest.approx(0.7)]


def test_rate_limit_spaces_out_parallel_threads(monkeypatch):
    """Четыре потока стартуют по очереди, а не все разом после одной общей паузы."""
    monkeypatch.setattr(asn_module, "_last_request_time", 0.0)
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(_rate_limit, [0.05] * 4))

    assert time.monotonic() - start >= 0.14
