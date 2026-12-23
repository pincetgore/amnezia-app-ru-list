from ipaddress import IPv4Network
from pathlib import Path

import pytest
import yaml

import main as app
from core.config import load_config, parse_config
from output.formatter import aggregate_networks, write_output
from resolvers.dns import DNSResolver

CONFIG_PATH = Path(__file__).resolve().parent / "config.yaml"


def test_aggregate_cidrs_removes_subnets():
    """Проверяет, что мелкие подсети поглощаются более крупными."""
    ips = [
        IPv4Network("10.0.0.0/8"),
        IPv4Network("10.1.0.0/16"),  # Должно поглотиться первой строкой
        IPv4Network("192.168.1.1/32"),
    ]
    result = aggregate_networks(ips)
    result_strs = [str(net) for net in result]

    assert "10.0.0.0/8" in result_strs
    assert "10.1.0.0/16" not in result_strs, "Вложенная подсеть 10.1.0.0/16 не была удалена!"
    assert "192.168.1.1/32" in result_strs


def test_aggregate_cidrs_ignores_default_route():
    """Проверяет, что 0.0.0.0/0 отфильтровывается и не схлопывает все подсети в 1."""
    ips = [
        IPv4Network("0.0.0.0/0"),
        IPv4Network("10.0.0.0/8"),
        IPv4Network("77.88.0.0/18"),
    ]
    result = aggregate_networks(ips)
    result_strs = [str(net) for net in result]

    assert "0.0.0.0/0" not in result_strs
    assert "10.0.0.0/8" in result_strs
    assert "77.88.0.0/18" in result_strs
    assert len(result) == 2


@pytest.mark.parametrize(
    "config",
    [
        {},
        [],  # Корень не словарь
        {"services": ["Service"]},  # Сервис не словарь
        {"services": [{"name": " ", "domains": ["example.com"]}]},  # Пустое имя
        {"services": [{"name": "Service", "asn": [], "domains": []}]},  # Нет ни ASN, ни доменов, ни ip_ranges
        {"services": [{"name": "Service", "asn": [0]}]},  # ASN не положительный
        {"services": [{"name": "Service", "asn": [True]}]},  # bool вместо ASN
        {"services": [{"name": "Service", "ip_ranges": [167772160]}]},  # Не строка
        {"services": [], "dns": []},  # dns не словарь
        {"services": [], "dns": {"nameservers": [8888]}},  # Сервер не строка
        {"services": [], "dns": {"nameservers": ["dns.google"]}},  # Сервер не IPv4
        {"services": [{"name": "Service", "domains": "example.com"}]},
        {"services": [{"name": "Service", "ip_ranges": ["not-a-network"]}]},
        {"services": [{"name": "Service", "domain": ["example.com"]}]},  # Опечатка в ключе: domain вместо domains
        {"services": [{"name": "Service", "extra_field": 123, "domains": ["example.com"]}]},  # Неизвестное поле
        {"services": [{"name": "Service", "domains": [123]}]},  # Домен не строка
        {"services": [{"name": "Service", "domains": [" example.com "]}]},  # Пробелы по краям
        {"services": [{"name": "Service", "domains": ["exam ple.com"]}]},  # Пробел внутри
        {"services": [{"name": "Service", "domains": ["*.example.com"]}]},  # Wildcard домен
        {"services": [{"name": "Service", "domains": ["https://example.com"]}]},  # Схема URL
        {"services": [{"name": "Service", "domains": ["example.com/"]}]},  # Слеш на конце
        {"services": [{"name": "Service", "domains": ["example.com/path"]}]},  # Путь
        {"services": [{"name": "Service", "domains": ["exam\tple.com"]}]},  # Таб внутри
        {"services": [{"name": "Service", "domains": ["example.com:443"]}]},  # Порт
        {"services": [{"name": "Service", "domains": ["example..com"]}]},  # Пустая метка
        {"services": [{"name": "Service", "domains": ["example"]}]},  # Нет зоны
        {"services": [{"name": "Service", "domains": ["д" * 64 + ".рф"]}]},  # Не переводится в punycode
        {"services": [{"name": "Service", "ip_ranges": ["77.88.8.8/1"]}]},  # Опечатка в маске: пол-интернета
        {"services": [{"name": "Service", "ip_ranges": ["8.0.0.0/7"]}]},  # Шире /8
        {"services": [{"name": "Service", "ip_ranges": ["77.88.55.66/8"]}]},  # Биты хоста: опечатка в маске
        {"services": [{"name": "Service", "domains": ["93.184.216.34"]}]},  # IP вместо домена
        {"services": [{"name": "Service", "domains": ["example.com"], 1: 2, "a": 3}]},  # Ключи разных типов
        {"services": [], "dns": {1: 2, "a": 3}},
        {"services": [], 1: 2, "a": 3},
        {"services": [], "dns": {"nameservers": []}},
        {"services": [], "dns": {"timeout": 0}},
        {"services": [], "dns": {"timeout": float("nan")}},
        {"services": [], "dns": {"timeout": float("inf")}},
        {"services": [], "dns": {"max_workers": 2.5}},
        {"services": [], "dns": {"exclude_asn": 13335}},
        {"services": [], "dns": {"exclude_asn": ["13335"]}},
        {"services": [], "dns": {"exclude_asns": [13335]}},  # Опечатка в ключе dns
        {"services": [], "dns_config": {"exclude_asn": [13335]}},  # Неизвестный корневой ключ
    ],
)
def test_parse_config_rejects_invalid_values(config):
    """Ошибочная конфигурация должна быть отклонена до сетевых запросов."""
    with pytest.raises(ValueError):
        parse_config(config)


def test_parse_config_accepts_smallest_values():
    """Единица — допустимые ASN и max_workers; ip_range без маски — это один адрес."""
    config = parse_config(
        {"services": [{"name": "S", "asn": [1], "ip_ranges": ["10.0.0.1"]}], "dns": {"max_workers": 1}}
    )

    assert config.services[0].asn == [1]
    assert config.services[0].ip_ranges == [IPv4Network("10.0.0.1/32")]
    assert config.dns.max_workers == 1


def test_parse_config_accepts_slash8_multicast_and_idn():
    """/8 — самая широкая маска; шире допускается только multicast. Кириллица и дефисы в доменах законны."""
    ip_ranges = ["10.0.0.0/8", "224.0.0.0/4"]
    domains = ["пример.рф", "xn--e1afmkfd.xn--p1ai", "my-app_1.Example.com"]
    config = parse_config({"services": [{"name": "S", "domains": domains, "ip_ranges": ip_ranges}]})

    assert config.services[0].ip_ranges == [IPv4Network(r) for r in ip_ranges]
    assert config.services[0].domains == domains


@pytest.mark.parametrize(
    "content",
    [
        None,
        "services: [unclosed",
        "services:\n  - name: S\n    domain: [a.ru]\n",
        "services:\n  - name: S\n    domains: [a.ru]\n    domains: [b.ru]\n",
        "services: []\ndns:\n  exclude_asn: [13335]\n  exclude_asn: [54113]\n",
    ],
    ids=["missing-file", "broken-yaml", "invalid-config", "repeated-domains", "repeated-exclude-asn"],
)
def test_load_config_exits_with_code_1_on_bad_file(tmp_path: Path, content):
    """Плохой файл конфигурации останавливает запуск с кодом 1 до сетевых запросов."""
    path = tmp_path / "config.yaml"
    if content is not None:
        path.write_text(content, encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        load_config(path)

    assert exc_info.value.code == 1


def test_load_config_exits_with_code_1_on_unreadable_file(tmp_path: Path):
    """Файл не в UTF-8 и папка вместо файла дают понятную ошибку, а не traceback."""
    cp1251 = tmp_path / "cp1251.yaml"
    cp1251.write_bytes("services: [{name: Банк, domains: [a.ru]}]".encode("cp1251"))

    for path in (cp1251, tmp_path):
        with pytest.raises(SystemExit) as exc_info:
            load_config(path)
        assert exc_info.value.code == 1


# По 10 ASN и доменов: один сбой — ровно 10%, это ещё предупреждение, а не остановка.
CLI_CONFIG = (
    "services:\n"
    "  - name: TestService\n"
    f"    asn: [12345, 23456, {', '.join(str(64500 + i) for i in range(8))}]\n"
    f"    domains: [good.example, bad.example, {', '.join(f'd{i}.example' for i in range(8))}]\n"
    "    ip_ranges: [192.0.2.1/32]\n"
)


def _run_cli(
    tmp_path: Path, monkeypatch, failing_asns: set[int], failing_domains: set[str], config: str = CLI_CONFIG
) -> Path:
    """Запускает main() с фейковыми ASN/DNS: указанные в failing_* не резолвятся."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(config, encoding="utf-8")
    output_path = tmp_path / "ip-list.json"

    def fake_dns(_self, domains):
        return {d: ([], d) if d in failing_domains else ([IPv4Network("198.51.100.1/32")], None) for d in domains}

    monkeypatch.setattr(app.sys, "argv", ["main.py", "-c", str(config_path), "-o", str(output_path)])
    monkeypatch.setattr(app, "resolve_asn", lambda asn: [] if asn in failing_asns else [IPv4Network("203.0.113.0/24")])
    monkeypatch.setattr(DNSResolver, "resolve", fake_dns)
    app.main()
    return output_path


@pytest.mark.parametrize(
    ("failing_asns", "failing_domains", "heading", "item"),
    [
        (set(), {"bad.example"}, "Domains that could not be resolved:", "bad.example"),
        ({12345}, set(), "ASNs that could not be resolved or returned no prefixes:", "AS12345 (TestService)"),
    ],
    ids=["dns", "asn"],
)
def test_single_failure_writes_output_and_reports_it(
    tmp_path: Path, monkeypatch, capsys, failing_asns, failing_domains, heading, item
):
    """Отдельный недоступный домен или ASN выводится как предупреждение и не останавливает выпуск."""
    output_path = _run_cli(tmp_path, monkeypatch, failing_asns=failing_asns, failing_domains=failing_domains)
    captured = capsys.readouterr()
    assert output_path.exists()
    assert heading in captured.out
    assert item in captured.out


@pytest.mark.parametrize(
    ("failing_asns", "failing_domains"),
    [
        ({12345, 23456}, set()),
        (set(), {"good.example", "bad.example"}),
    ],
)
def test_mass_failure_keeps_previous_output(tmp_path: Path, monkeypatch, failing_asns, failing_domains):
    """Если легли RIPE или DNS, почти пустой список (только ip_ranges) не публикуется."""
    output_path = tmp_path / "ip-list.json"
    output_path.write_text("previous good list", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        _run_cli(tmp_path, monkeypatch, failing_asns, failing_domains)

    assert exc_info.value.code == 1
    assert output_path.read_text(encoding="utf-8") == "previous good list"


@pytest.mark.parametrize(
    "config",
    ["services: []\n", "services:\n  - name: S\n    ip_ranges: [0.0.0.0/0]\n"],
    ids=["no-services", "default-route"],
)
def test_config_without_usable_networks_exits_without_writing(tmp_path: Path, monkeypatch, config):
    """Пустой список не пишется, 0.0.0.0/0 отклоняется при чтении конфига; запуск падает с кодом 1."""
    with pytest.raises(SystemExit) as exc_info:
        _run_cli(tmp_path, monkeypatch, set(), set(), config=config)

    assert exc_info.value.code == 1
    assert not (tmp_path / "ip-list.json").exists()


def test_aggregate_cidrs_rejects_merge_into_default_route():
    """Две половины интернета (/1 + /1) не должны слиться в 0.0.0.0/0."""
    with pytest.raises(ValueError, match="0.0.0.0/0"):
        aggregate_networks([IPv4Network("0.0.0.0/1"), IPv4Network("128.0.0.0/1")])


def test_write_output_replaces_existing_file_sorted(tmp_path: Path):
    """Успешная запись заменяет старое содержимое полным JSON, сети по возрастанию."""
    output_path = tmp_path / "ip-list.json"
    output_path.write_text("old and invalid content", encoding="utf-8")

    result = write_output(
        [IPv4Network("192.0.2.2/32"), IPv4Network("10.0.0.0/8"), IPv4Network("192.0.2.1/32")],
        str(output_path),
    )

    # Точный текст: случайная смена формата ip-list.json должна ломать тест.
    assert output_path.read_text(encoding="utf-8") == (
        "[\n"
        '  {\n    "hostname": "10.0.0.0/8",\n    "ip": ""\n  },\n'
        '  {\n    "hostname": "192.0.2.1/32",\n    "ip": ""\n  },\n'
        '  {\n    "hostname": "192.0.2.2/32",\n    "ip": ""\n  }\n'
        "]\n"
    )
    assert result == [IPv4Network("10.0.0.0/8"), IPv4Network("192.0.2.1/32"), IPv4Network("192.0.2.2/32")]


def test_write_output_plain_format_creates_missing_dirs(tmp_path: Path):
    output_path = tmp_path / "out" / "nested" / "cidrs.txt"
    write_output([IPv4Network("192.0.2.1/32"), IPv4Network("10.0.0.0/8")], str(output_path), "plain")
    assert output_path.read_text(encoding="utf-8") == "10.0.0.0/8\n192.0.2.1/32\n"


def test_write_output_rejects_unknown_format_without_writing(tmp_path: Path):
    output_path = tmp_path / "ip-list.csv"
    with pytest.raises(ValueError, match="csv"):
        write_output([IPv4Network("192.0.2.1/32")], str(output_path), "csv")
    assert not output_path.exists()


def test_write_output_keeps_previous_file_when_nothing_to_write(tmp_path: Path):
    """Пустой результат не затирает предыдущий список."""
    output_path = tmp_path / "ip-list.json"
    output_path.write_text("previous good list", encoding="utf-8")

    assert write_output([], str(output_path)) == []
    assert output_path.read_text(encoding="utf-8") == "previous good list"


def test_config_yaml_is_valid():
    """Рабочий config.yaml проходит ту же валидацию, что и при запуске."""
    load_config(CONFIG_PATH)


@pytest.mark.parametrize("field_name", ["domains", "asn", "ip_ranges"])
def test_no_duplicates_config(field_name):
    """Проверяет отсутствие дубликатов доменов, ASN и IP-диапазонов во всем config.yaml."""
    with open(CONFIG_PATH, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    seen_items = {}
    duplicates = []

    for service in config.get("services", []):
        service_name = service.get("name", "Unknown")
        for item in service.get(field_name) or []:
            if item in seen_items:
                duplicates.append(f"{item} (в '{service_name}' и '{seen_items[item]}')")
            else:
                seen_items[item] = service_name

    assert not duplicates, f"Найдены дубликаты в '{field_name}':\n" + "\n".join(duplicates)


def test_loopback_covers_localhost():
    """Проверяет, что диапазон loopback в конфигурации покрывает 127.0.0.1 (localhost)."""
    from ipaddress import IPv4Address

    with open(CONFIG_PATH, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    local_service = next(s for s in config["services"] if "Локальные сети" in s["name"])
    networks = [IPv4Network(cidr) for cidr in local_service["ip_ranges"]]
    localhost = IPv4Address("127.0.0.1")
    assert any(localhost in net for net in networks), "Диапазон loopback должен покрывать 127.0.0.1"
