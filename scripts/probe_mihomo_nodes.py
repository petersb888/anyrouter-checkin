"""Select the first Mihomo node that can use the supplied LinuxDO session.

The proxy itself being reachable is not enough for LinuxDO: a node can return
an HTTP response while Cloudflare still serves a challenge page.  This helper
switches the Mihomo select group one node at a time and probes the Discourse
session endpoint through the selected node.

A plain urllib request is easy for Cloudflare to challenge, so a challenge
response does not mean a real browser would fail: the DrissionPage runtime
handles the WAF itself and validates the session afterwards.  Therefore this
script only hard-fails when no node can reach LinuxDO at all; otherwise it
leaves the most promising node selected and lets the browser decide.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

DEFAULT_CONTROLLER_URL = 'http://127.0.0.1:9090'
DEFAULT_GROUP = 'CHECKIN'
DEFAULT_PROVIDER = 'subscription'
DEFAULT_COOKIE_ENV = 'PROXY_NODE_PROBE_COOKIE'
DEFAULT_SWITCH_TIMEOUT = 8.0
DEFAULT_REQUEST_TIMEOUT = 20.0
DEFAULT_PROVIDER_READY_TIMEOUT = 90.0
MAX_RESPONSE_BYTES = 2_000_000
CONTROLLER_OPENER = build_opener(ProxyHandler({}))
# Fallback preference when no node passes the session probe: a node whose JSON
# came through without a challenge pinpoints an invalid cookie (and its exit is
# demonstrably clean), then any node Cloudflare only challenged, then any other
# non-JSON HTTP response.  Nodes with network errors are never eligible.
FALLBACK_CLASSIFICATION_ORDER = (
	'json-without-authentication',
	'cloudflare-challenge',
	'non-json-response',
)
_INFO_NODE_MARKERS = (
	'剩余流量',
	'已用流量',
	'总流量',
	'永久流量',
	'流量重置',
	'距离下次重置',
	'重置剩余',
	'套餐到期',
	'到期时间',
	'过期时间',
	'服务到期',
	'官网',
	'更新软件',
	'更新订阅',
	'建议每天',
	'请充值',
	'如果很少节点',
	'最新地址',
	'备用地址',
	'失联',
	'电报群',
	'tg群',
	'频道',
)
_NATIVE_NODE_MARKERS = ('原生', '家宽', '住宅', 'native', 'residential')
_ASIA_DIRECT_MARKERS = ('台湾', '韩国', '香港', '日本', '新加坡', 'taiwan', 'korea', 'hong', 'japan', 'singapore')
_TRANSIT_MARKERS = ('专线', '2x', 'relay', 'iplc', 'iepl')
_IPV6_MARKER_RE = re.compile(r'ipv6', re.IGNORECASE)
_ISP_MARKER_RE = re.compile(r'(?<![a-z0-9])isp(?![a-z0-9])', re.IGNORECASE)
_INFO_NODE_PRIORITY = 4


def _node_priority(name: str) -> int:
	"""Prefer native/residential exits over regular Asia, other, IPv6, and banner entries."""

	lower = name.lower()
	if any(marker in lower for marker in _INFO_NODE_MARKERS):
		return _INFO_NODE_PRIORITY
	if _IPV6_MARKER_RE.search(name):
		return 3
	if any(marker in lower for marker in _NATIVE_NODE_MARKERS) or _ISP_MARKER_RE.search(name):
		return 0
	if any(marker in lower for marker in _ASIA_DIRECT_MARKERS) and not any(
		marker in lower for marker in _TRANSIT_MARKERS
	):
		return 1
	return 2


def prioritize_nodes(nodes: list[str]) -> list[str]:
	"""Stably order candidate nodes by residential preference without dropping banner entries."""

	return sorted(nodes, key=_node_priority)


@dataclass(frozen=True)
class ProbeResult:
	"""Safe, non-sensitive result metadata for one node probe."""

	status: int | None
	classification: str


def _read_response(response: Any) -> bytes:
	return response.read(MAX_RESPONSE_BYTES + 1)[:MAX_RESPONSE_BYTES]


def _request_controller(
	url: str,
	*,
	method: str = 'GET',
	payload: dict[str, str] | None = None,
	timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[int, bytes]:
	data = json.dumps(payload).encode('utf-8') if payload is not None else None
	headers = {'Accept': 'application/json'}
	if data is not None:
		headers['Content-Type'] = 'application/json'
	request = Request(url, data=data, headers=headers, method=method)
	try:
		with CONTROLLER_OPENER.open(request, timeout=timeout) as response:
			return int(response.status), _read_response(response)
	except HTTPError as exc:
		raise RuntimeError(f'Mihomo controller returned HTTP {exc.code} for {method} {url}') from exc
	except (URLError, TimeoutError, OSError) as exc:
		raise RuntimeError(f'Mihomo controller request failed for {method} {url}: {exc}') from exc


def _controller_json(controller_url: str, path: str) -> dict[str, Any]:
	status, body = _request_controller(f'{controller_url.rstrip("/")}{path}')
	if status < 200 or status >= 300:
		raise RuntimeError(f'Mihomo controller returned HTTP {status} for {path}')
	try:
		data = json.loads(body)
	except json.JSONDecodeError as exc:
		raise RuntimeError(f'Mihomo controller returned invalid JSON for {path}') from exc
	if not isinstance(data, dict):
		raise RuntimeError(f'Mihomo controller returned an unexpected response for {path}')
	return data


def _get_group_state(controller_url: str, group: str) -> tuple[list[str], str]:
	data = _controller_json(controller_url, f'/proxies/{quote(group, safe="")}')
	all_nodes = data.get('all')
	if not isinstance(all_nodes, list):
		raise RuntimeError(f'Mihomo group {group!r} did not return a node list')
	nodes = [node for node in all_nodes if isinstance(node, str) and node.strip()]
	current = data.get('now')
	return nodes, current if isinstance(current, str) else ''


def _get_provider_nodes(controller_url: str, provider: str) -> list[str]:
	"""Return the live node names loaded by one Mihomo proxy provider."""

	data = _controller_json(controller_url, f'/providers/proxies/{quote(provider, safe="")}')
	# Some Clash API-compatible implementations wrap the provider object in a
	# top-level ``providers`` map even for the single-provider endpoint.
	if 'providers' in data and isinstance(data['providers'], dict):
		provider_data = data['providers'].get(provider)
		if isinstance(provider_data, dict):
			data = provider_data

	proxies = data.get('proxies')
	if not isinstance(proxies, list):
		raise RuntimeError(f'Mihomo provider {provider!r} did not return a proxy list')

	nodes: list[str] = []
	for proxy in proxies:
		if isinstance(proxy, str):
			name = proxy
		elif isinstance(proxy, dict):
			name = proxy.get('name')
		else:
			name = None
		if isinstance(name, str) and name.strip() and name not in nodes:
			nodes.append(name)
	return nodes


def _select_node(controller_url: str, group: str, node: str) -> None:
	status, _ = _request_controller(
		f'{controller_url.rstrip("/")}/proxies/{quote(group, safe="")}',
		method='PUT',
		payload={'name': node},
	)
	if status < 200 or status >= 300:
		raise RuntimeError(f'Mihomo controller returned HTTP {status} while selecting {node}')


def _wait_for_node(
	controller_url: str,
	group: str,
	node: str,
	*,
	timeout: float,
) -> bool:
	deadline = time.monotonic() + timeout
	while time.monotonic() < deadline:
		try:
			_, current = _get_group_state(controller_url, group)
		except RuntimeError:
			current = ''
		if current == node:
			return True
		time.sleep(0.25)
	return False


def _wait_for_candidates(
	controller_url: str,
	group: str,
	*,
	timeout: float,
	provider: str = DEFAULT_PROVIDER,
) -> tuple[list[str], str]:
	"""Wait for the provider and group to expose the real subscription nodes.

	Mihomo creates a temporary ``COMPATIBLE`` adapter while a proxy provider is
	still loading. The group API can therefore return a non-empty list before
	the subscription has actually been fetched. Use the provider API as the
	source of truth and only return names that have also appeared in the group.
	"""

	deadline = time.monotonic() + timeout
	last_error = 'unknown controller error'
	while time.monotonic() < deadline:
		try:
			provider_nodes = _get_provider_nodes(controller_url, provider)
			group_nodes, current = _get_group_state(controller_url, group)
			group_node_set = set(group_nodes)
			nodes = [node for node in provider_nodes if node in group_node_set]
			if nodes:
				return nodes, current
			if provider_nodes:
				last_error = (
					f'provider {provider!r} loaded {len(provider_nodes)} node(s), '
					f'but group {group!r} exposes none yet'
				)
			else:
				last_error = f'provider {provider!r} has no subscription nodes yet'
		except RuntimeError as exc:
			last_error = str(exc)
		time.sleep(0.5)
	raise RuntimeError(
		f'Mihomo provider {provider!r} did not expose usable nodes within '
		f'{timeout:g}s: {last_error}'
	)


def classify_probe_response(status: int | None, body: bytes) -> str:
	"""Classify a response without returning any session or page contents."""

	text = body.decode('utf-8', errors='replace')
	lower_text = text.lower()
	try:
		data = json.loads(text)
	except json.JSONDecodeError:
		data = None

	if (
		status is not None
		and 200 <= status < 300
		and isinstance(data, dict)
		and isinstance(data.get('current_user'), dict)
		and data['current_user'].get('id')
	):
		return 'authenticated'
	if any(marker in lower_text for marker in ('cloudflare', 'cf-chl', 'just a moment', 'access denied')):
		return 'cloudflare-challenge'
	if status is None:
		return 'network-error'
	if isinstance(data, dict):
		return 'json-without-authentication'
	return 'non-json-response'


def _probe_node(
	proxy_url: str,
	probe_url: str,
	cookie: str,
	*,
	timeout: float,
) -> ProbeResult:
	opener = build_opener(
		ProxyHandler({'http': proxy_url, 'https': proxy_url}),
	)
	request = Request(
		probe_url,
		headers={
			'Accept': 'application/json',
			'Cookie': cookie,
			'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36',
		},
	)
	try:
		with opener.open(request, timeout=timeout) as response:
			status = int(response.status)
			body = _read_response(response)
	except HTTPError as exc:
		status = int(exc.code)
		body = _read_response(exc)
	except (URLError, TimeoutError, OSError):
		return ProbeResult(status=None, classification='network-error')
	return ProbeResult(status=status, classification=classify_probe_response(status, body))


def _browser_verify_nodes(
	controller_url: str,
	group: str,
	proxy_url: str,
	nodes: list[str],
	*,
	switch_timeout: float,
	target_url: str = 'https://linux.do/',
) -> str | None:
	"""Use headless CloakBrowser to pick the first node that actually clears Cloudflare."""
	from cloakbrowser import launch_async

	async def _run() -> str | None:
		browser = await launch_async(headless=True, proxy={'server': proxy_url})
		try:
			for index, node in enumerate(nodes, start=1):
				print(f'[INFO] Browser probing node {index}/{len(nodes)}: {node}')
				try:
					_select_node(controller_url, group, node)
				except RuntimeError as exc:
					print(f'[WARN] Node {node} could not be selected: {exc}')
					continue
				if not _wait_for_node(controller_url, group, node, timeout=switch_timeout):
					print(f'[WARN] Node {node} did not become active within {switch_timeout:g}s')
					continue

				context = await browser.new_context()
				page = await context.new_page()
				try:
					await page.goto(target_url, wait_until='domcontentloaded', timeout=10_000)
					cleared = False
					title = ''
					for _ in range(7):
						title = (await page.title() or '').strip()
						lower_title = title.lower()
						if (
							title
							and 'just a moment' not in lower_title
							and '请稍候' not in lower_title
							and 'linux do' in lower_title
						):
							cleared = True
							break
						await asyncio.sleep(1.0)
					if cleared:
						print(f'[SUCCESS] Node {node} passed Cloudflare in CloakBrowser ({title!r})')
						return node
					print(f'[WARN] Node {node} did not clear Cloudflare in browser ({title!r})')
				except Exception as exc:
					print(f'[WARN] Node {node} browser probe failed: {type(exc).__name__}')
				finally:
					await context.close()
			return None
		finally:
			await browser.close()

	return asyncio.run(_run())


def probe_nodes(
	controller_url: str,
	group: str,
	proxy_url: str,
	probe_url: str,
	cookie: str,
	*,
	provider: str = DEFAULT_PROVIDER,
	switch_timeout: float = DEFAULT_SWITCH_TIMEOUT,
	request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
	provider_ready_timeout: float = DEFAULT_PROVIDER_READY_TIMEOUT,
	node_limit: int = 0,
	browser_verify: bool = False,
	browser_probe_fn: Callable[..., str | None] | None = None,
) -> str | None:
	"""Try nodes in group order and leave the successful node selected.

	Nodes that answer the session probe without a Cloudflare challenge are
	preferred.  When none qualifies, the most promising reachable node stays
	selected so the browser runtime can handle the WAF itself; only a run with
	zero reachable nodes returns ``None``.
	"""

	nodes, _ = _wait_for_candidates(
		controller_url,
		group,
		timeout=max(provider_ready_timeout, switch_timeout),
		provider=provider,
	)
	nodes = prioritize_nodes(nodes)
	if node_limit > 0:
		nodes = nodes[:node_limit]
	if not nodes:
		print(f'[FAILED] Mihomo group {group!r} contains no candidate nodes', file=sys.stderr)
		return None

	if browser_verify:
		browser_candidates = [node for node in nodes if _node_priority(node) < 3] or [
			node for node in nodes if _node_priority(node) < _INFO_NODE_PRIORITY
		] or nodes
		probe_runner = browser_probe_fn or _browser_verify_nodes
		matched = probe_runner(
			controller_url,
			group,
			proxy_url,
			browser_candidates,
			switch_timeout=switch_timeout,
		)
		if matched:
			return matched
		print('[WARN] No node cleared Cloudflare in browser probe; falling back to HTTP session probe')

	print(f'[INFO] Probing {len(nodes)} subscription node(s) against LinuxDO session API')
	best_node: str | None = None
	best_rank: tuple[int, int] | None = None
	best_classification: str | None = None
	best_status: int | None = None
	for index, node in enumerate(nodes, start=1):
		print(f'[INFO] Testing node {index}/{len(nodes)}: {node}')
		try:
			_select_node(controller_url, group, node)
		except RuntimeError as exc:
			print(f'[WARN] Node {node} could not be selected: {exc}')
			continue
		if not _wait_for_node(controller_url, group, node, timeout=switch_timeout):
			print(f'[WARN] Node {node} did not become active within {switch_timeout:g}s')
			continue

		result = _probe_node(proxy_url, probe_url, cookie, timeout=request_timeout)
		status_text = str(result.status) if result.status is not None else '000'
		if result.classification == 'authenticated':
			print(f'[SUCCESS] Node {node} returned an authenticated LinuxDO session (HTTP {status_text})')
			return node
		if result.classification in FALLBACK_CLASSIFICATION_ORDER:
			rank = (
				1 if _node_priority(node) == _INFO_NODE_PRIORITY else 0,
				FALLBACK_CLASSIFICATION_ORDER.index(result.classification),
			)
			if best_rank is None or rank < best_rank:
				best_node = node
				best_rank = rank
				best_classification = result.classification
				best_status = result.status
		print(f'[WARN] Node {node} rejected the session probe: HTTP {status_text}, {result.classification}')

	if best_node is None:
		print(
			'[FAILED] No subscription node could reach LinuxDO at all (all network errors); '
			'check the subscription and its nodes',
			file=sys.stderr,
		)
		return None

	status_text = str(best_status) if best_status is not None else '000'
	if best_classification == 'json-without-authentication':
		print(
			f'[WARN] Cloudflare allowed the session probe but the session is not authenticated '
			f'(HTTP {status_text}); LINUXDO_COOKIES may be expired'
		)
	else:
		print(
			f'[WARN] No node passed the session probe without a Cloudflare challenge; '
			f'the browser will handle the WAF'
		)
	print(f'[INFO] Falling back to node {best_node} (HTTP {status_text}, {best_classification})')
	try:
		_select_node(controller_url, group, best_node)
		_wait_for_node(controller_url, group, best_node, timeout=switch_timeout)
	except RuntimeError as exc:
		print(f'[WARN] Could not re-select fallback node {best_node}: {exc}')
	return best_node


def main() -> int:
	parser = argparse.ArgumentParser(description='Probe Mihomo nodes against the LinuxDO session endpoint')
	parser.add_argument('--controller-url', default=DEFAULT_CONTROLLER_URL)
	parser.add_argument('--group', default=DEFAULT_GROUP)
	parser.add_argument('--provider', default=DEFAULT_PROVIDER)
	parser.add_argument('--proxy-url', required=True)
	parser.add_argument('--probe-url', required=True)
	parser.add_argument('--cookie-env', default=DEFAULT_COOKIE_ENV)
	parser.add_argument('--switch-timeout', type=float, default=DEFAULT_SWITCH_TIMEOUT)
	parser.add_argument('--request-timeout', type=float, default=DEFAULT_REQUEST_TIMEOUT)
	parser.add_argument('--provider-ready-timeout', type=float, default=DEFAULT_PROVIDER_READY_TIMEOUT)
	parser.add_argument('--node-limit', type=int, default=0)
	parser.add_argument('--browser-verify', action='store_true')
	args = parser.parse_args()

	cookie = os.getenv(args.cookie_env, '').strip()
	if not cookie:
		print(f'[FAILED] {args.cookie_env} is required for an authenticated node probe', file=sys.stderr)
		return 1
	if (
		args.switch_timeout <= 0
		or args.request_timeout <= 0
		or args.provider_ready_timeout <= 0
		or args.node_limit < 0
	):
		print('[FAILED] Probe timeouts must be positive and node limit must be non-negative', file=sys.stderr)
		return 1

	try:
		selected = probe_nodes(
			args.controller_url,
			args.group,
			args.proxy_url,
			args.probe_url,
			cookie,
			provider=args.provider,
			switch_timeout=args.switch_timeout,
			request_timeout=args.request_timeout,
			provider_ready_timeout=args.provider_ready_timeout,
			node_limit=args.node_limit,
			browser_verify=args.browser_verify,
		)
	except RuntimeError as exc:
		print(f'[FAILED] {exc}', file=sys.stderr)
		return 1
	return 0 if selected else 1


if __name__ == '__main__':
	raise SystemExit(main())
