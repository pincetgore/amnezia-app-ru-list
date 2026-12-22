"""Pipeline for resolving services into IP prefix lists."""

import logging
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from ipaddress import IPv4Network

from core.models import (
    AppConfig,
    PipelineResult,
    ServiceConfig,
    ServiceResult,
)
from resolvers.asn import resolve_asn
from resolvers.dns import DNSResolver

logger = logging.getLogger(__name__)

# RIPE допускает до 8 одновременных запросов с одного IP; берём половину.
ASN_WORKERS = 4

ASNResolve = Callable[[int], list[IPv4Network]]
DNSResolve = Callable[[list[str]], Mapping[str, tuple[list[IPv4Network], str | None]]]
ASNLookups = Mapping[int, Future[list[IPv4Network]]]


def _excluding_asn(net: IPv4Network, excluded: Mapping[IPv4Network, int]) -> int | None:
    """Возвращает ASN из excluded, чей префикс содержит net, или None."""
    for prefixlen in range(net.prefixlen, 7, -1):
        asn = excluded.get(net.supernet(new_prefix=prefixlen))
        if asn is not None:
            return asn
    return None


class ListBuilderPipeline:
    """Orchestrates resolution of ASN prefixes, DNS domain names, and static IP ranges."""

    def __init__(self, asn_resolve: ASNResolve = resolve_asn, dns_resolve: DNSResolve | None = None) -> None:
        self._asn_resolve = asn_resolve
        self._dns_resolve = dns_resolve

    def _resolve_all_domains(self, config: AppConfig) -> Mapping[str, tuple[list[IPv4Network], str | None]]:
        """Resolves every domain of every service in one shared worker pool."""
        all_domains = [domain for service in config.services for domain in service.domains]
        if not all_domains:
            return {}
        dns_resolve = self._dns_resolve
        if dns_resolve is None:
            dns_resolve = DNSResolver(
                nameservers=config.dns.nameservers,
                timeout=config.dns.timeout,
                max_workers=config.dns.max_workers,
            ).resolve
        try:
            return dns_resolve(all_domains)
        except Exception as e:
            logger.warning("DNS resolution failed: %s", e)
            logger.debug("Exception details:", exc_info=True)
            return {domain: ([], domain) for domain in all_domains}

    def _excluded_networks(self, config: AppConfig, lookups: ASNLookups) -> dict[IPv4Network, int]:
        """Collects prefixes of dns.exclude_asn networks as {prefix: ASN}.

        Fails instead of skipping: without these prefixes CDN addresses would be published.
        """
        excluded: dict[IPv4Network, int] = {}
        for asn in config.dns.exclude_asn:
            prefixes = lookups[asn].result()
            if not prefixes:
                raise RuntimeError(f"No prefixes resolved for excluded AS{asn}")
            excluded.update(dict.fromkeys(prefixes, asn))
        return excluded

    def run(self, config: AppConfig) -> PipelineResult:
        """Executes the pipeline over all services in the configuration."""
        dns_results = self._resolve_all_domains(config)
        exclude_asn = config.dns.exclude_asn if dns_results else []
        asns = dict.fromkeys([*exclude_asn, *(asn for service in config.services for asn in service.asn)])
        executor = ThreadPoolExecutor(max_workers=ASN_WORKERS)
        try:
            lookups = {asn: executor.submit(self._asn_resolve, asn) for asn in asns}
            return self._collect(config, dns_results, lookups)
        finally:
            # При остановке из-за exclude_asn не ждём сотни оставшихся запросов.
            executor.shutdown(cancel_futures=True)

    def _collect(
        self,
        config: AppConfig,
        dns_results: Mapping[str, tuple[list[IPv4Network], str | None]],
        lookups: ASNLookups,
    ) -> PipelineResult:
        """Builds the result from DNS answers and running ASN lookups."""
        excluded = self._excluded_networks(config, lookups) if dns_results else {}
        result = PipelineResult(
            asn_total=sum(len(s.asn) for s in config.services),
            dns_warnings=[warning for _nets, warning in dns_results.values() if warning],
            domain_total=len(dns_results),
        )

        for service in config.services:
            networks, warnings = self._asn_networks(service, lookups)
            result.asn_warnings.extend(warnings)
            networks.extend(_dns_networks(service, dns_results, excluded))
            networks.extend(service.ip_ranges)
            result.service_results.append(ServiceResult(name=service.name, networks=networks))

        return result

    def _asn_networks(self, service: ServiceConfig, lookups: ASNLookups) -> tuple[list[IPv4Network], list[str]]:
        """Prefixes of all ASNs of a service, plus a warning for each ASN that failed or returned nothing."""
        networks: list[IPv4Network] = []
        warnings: list[str] = []
        for asn in service.asn:
            try:
                prefixes = lookups[asn].result()
            except Exception as e:
                logger.warning("Failed to resolve AS%s for %s: %s", asn, service.name, e)
                logger.debug("Exception details:", exc_info=True)
                warnings.append(f"AS{asn} ({service.name}) - error: {e}")
                continue
            if prefixes:
                networks.extend(prefixes)
            else:
                logger.warning("No prefixes resolved for AS%s (%s)", asn, service.name)
                warnings.append(f"AS{asn} ({service.name})")
        return networks, warnings


def _dns_networks(
    service: ServiceConfig,
    dns_results: Mapping[str, tuple[list[IPv4Network], str | None]],
    excluded: Mapping[IPv4Network, int],
) -> list[IPv4Network]:
    """DNS addresses of a service's domains, without addresses of excluded CDN networks."""
    networks: list[IPv4Network] = []
    for domain in service.domains:
        for net in dns_results[domain][0]:
            # Адрес глобального CDN общий с посторонними сайтами: их трафик ушёл бы мимо VPN.
            excluded_asn = _excluding_asn(net, excluded)
            if excluded_asn is None:
                networks.append(net)
            else:
                logger.info("Skipping %s for %s: address of excluded AS%s", net, domain, excluded_asn)
    return networks
