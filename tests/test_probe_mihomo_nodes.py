from __future__ import annotations

from scripts.probe_mihomo_nodes import (
	ProbeResult,
	_get_provider_nodes,
	classify_probe_response,
	prioritize_nodes,
	probe_nodes,
)


def test_classify_probe_response_accepts_authenticated_session() -> None:
	body = b'{"current_user":{"id":123,"username":"user"}}'

	assert classify_probe_response(200, body) == 'authenticated'


def test_classify_probe_response_detects_cloudflare_challenge() -> None:
	body = b'<title>Just a moment...</title><div id="cf-chl-widget"></div>'

	assert classify_probe_response(403, body) == 'cloudflare-challenge'


def test_classify_probe_response_distinguishes_unauthenticated_json() -> None:
	assert classify_probe_response(200, b'{"current_user":null}') == 'json-without-authentication'


def test_get_provider_nodes_accepts_single_provider_response(monkeypatch) -> None:
	monkeypatch.setattr(
		'scripts.probe_mihomo_nodes._controller_json',
		lambda *_args: {
			'name': 'subscription',
			'proxies': [
				{'name': 'node-1', 'type': 'vmess'},
				{'name': 'node-2', 'type': 'trojan'},
			],
		},
	)

	assert _get_provider_nodes('http://controller', 'subscription') == ['node-1', 'node-2']


def test_get_provider_nodes_accepts_wrapped_provider_response(monkeypatch) -> None:
	monkeypatch.setattr(
		'scripts.probe_mihomo_nodes._controller_json',
		lambda *_args: {
			'providers': {
				'subscription': {
					'proxies': [{'name': 'node-1'}, {'name': 'node-1'}, 'node-2'],
				}
			}
		},
	)

	assert _get_provider_nodes('http://controller', 'subscription') == ['node-1', 'node-2']


def test_wait_for_candidates_uses_provider_nodes_not_compatible_placeholder(monkeypatch) -> None:
	from scripts.probe_mihomo_nodes import _wait_for_candidates

	monkeypatch.setattr(
		'scripts.probe_mihomo_nodes._get_provider_nodes',
		lambda *_args: ['node-1', 'node-2'],
	)
	monkeypatch.setattr(
		'scripts.probe_mihomo_nodes._get_group_state',
		lambda *_args: (['COMPATIBLE', 'node-1', 'node-2'], 'COMPATIBLE'),
	)

	assert _wait_for_candidates('http://controller', 'CHECKIN', timeout=1, provider='subscription') == (
		['node-1', 'node-2'],
		'COMPATIBLE',
	)


def test_probe_nodes_switches_until_authenticated(monkeypatch) -> None:
	state = {'current': 'node-1'}

	def fake_candidates(_controller_url, _group, *, timeout, provider):
		return ['node-1', 'node-2'], state['current']

	def fake_select(_controller_url, _group, node):
		state['current'] = node

	def fake_probe(_proxy_url, _probe_url, _cookie, *, timeout):
		return ProbeResult(
			status=403 if state['current'] == 'node-1' else 200,
			classification=(
				'cloudflare-challenge' if state['current'] == 'node-1' else 'authenticated'
			),
		)

	monkeypatch.setattr('scripts.probe_mihomo_nodes._wait_for_candidates', fake_candidates)
	monkeypatch.setattr('scripts.probe_mihomo_nodes._select_node', fake_select)
	monkeypatch.setattr('scripts.probe_mihomo_nodes._wait_for_node', lambda *args, **kwargs: True)
	monkeypatch.setattr('scripts.probe_mihomo_nodes._probe_node', fake_probe)

	assert (
		probe_nodes(
			'http://controller',
			'CHECKIN',
			'http://proxy',
			'https://linux.do/session/current.json',
			'cookie',
			provider='subscription',
		)
		== 'node-2'
	)


def _install_probe_stub(monkeypatch, nodes: list[str], results: dict[str, ProbeResult]) -> list[str]:
	"""Stub out controller interactions; ``results`` is keyed by node name."""

	selected: list[str] = []
	current = {'node': nodes[0]}

	monkeypatch.setattr(
		'scripts.probe_mihomo_nodes._wait_for_candidates',
		lambda *_args, **_kwargs: (nodes, nodes[0]),
	)

	def fake_select(_controller_url, _group, node):
		selected.append(node)
		current['node'] = node

	monkeypatch.setattr('scripts.probe_mihomo_nodes._select_node', fake_select)
	monkeypatch.setattr('scripts.probe_mihomo_nodes._wait_for_node', lambda *_args, **_kwargs: True)
	monkeypatch.setattr(
		'scripts.probe_mihomo_nodes._probe_node',
		lambda _proxy_url, _probe_url, _cookie, *, timeout: results[current['node']],
	)
	return selected


def test_probe_nodes_falls_back_to_challenged_node(monkeypatch) -> None:
	selected = _install_probe_stub(
		monkeypatch,
		['node-1', 'node-2'],
		{node: ProbeResult(403, 'cloudflare-challenge') for node in ('node-1', 'node-2')},
	)

	assert (
		probe_nodes(
			'http://controller',
			'CHECKIN',
			'http://proxy',
			'https://linux.do/session/current.json',
			'cookie',
			provider='subscription',
		)
		== 'node-1'
	)
	# The fallback node must be left selected after the loop re-selects it.
	assert selected[-1] == 'node-1'


def test_probe_nodes_prefers_clean_json_exit_for_cookie_diagnosis(monkeypatch) -> None:
	_install_probe_stub(
		monkeypatch,
		['node-1', 'node-2'],
		{
			'node-1': ProbeResult(403, 'cloudflare-challenge'),
			'node-2': ProbeResult(200, 'json-without-authentication'),
		},
	)

	assert (
		probe_nodes(
			'http://controller',
			'CHECKIN',
			'http://proxy',
			'https://linux.do/session/current.json',
			'cookie',
			provider='subscription',
		)
		== 'node-2'
	)


def test_probe_nodes_fails_when_every_node_is_unreachable(monkeypatch) -> None:
	_install_probe_stub(
		monkeypatch,
		['node-1', 'node-2'],
		{node: ProbeResult(None, 'network-error') for node in ('node-1', 'node-2')},
	)

	assert (
		probe_nodes(
			'http://controller',
			'CHECKIN',
			'http://proxy',
			'https://linux.do/session/current.json',
			'cookie',
			provider='subscription',
		)
		is None
	)


def test_prioritize_nodes_ranks_native_first_and_banners_last() -> None:
	nodes = [
		'剩余流量：182.38 GB',
		'距离下次重置剩余：3 天',
		'2x专线-香港-4 (IPv6)',
		'新加坡1|高速下载|移动优化',
		'香港原生IP-1|勿跑大流量',
		'香港原生IP-2|勿跑大流量',
		'建议每天更新一次订阅',
	]

	assert prioritize_nodes(nodes) == [
		'香港原生IP-1|勿跑大流量',
		'香港原生IP-2|勿跑大流量',
		'新加坡1|高速下载|移动优化',
		'2x专线-香港-4 (IPv6)',
		'剩余流量：182.38 GB',
		'距离下次重置剩余：3 天',
		'建议每天更新一次订阅',
	]


def test_probe_nodes_falls_back_to_native_node_over_banner(monkeypatch) -> None:
	nodes = [
		'剩余流量：182.38 GB',
		'2x专线-香港-1',
		'香港原生IP-1|勿跑大流量',
		'香港原生IP-2|勿跑大流量',
	]
	selected = _install_probe_stub(
		monkeypatch,
		nodes,
		{node: ProbeResult(403, 'cloudflare-challenge') for node in nodes},
	)

	assert (
		probe_nodes(
			'http://controller',
			'CHECKIN',
			'http://proxy',
			'https://linux.do/session/current.json',
			'cookie',
			provider='subscription',
			node_limit=2,
		)
		== '香港原生IP-1|勿跑大流量'
	)
	assert selected[0] == '香港原生IP-1|勿跑大流量'
	assert selected[-1] == '香港原生IP-1|勿跑大流量'


def test_probe_nodes_does_not_let_banner_override_real_node(monkeypatch) -> None:
	nodes = [
		'剩余流量：182.38 GB',
		'香港原生IP-1|勿跑大流量',
	]
	_install_probe_stub(
		monkeypatch,
		nodes,
		{
			'剩余流量：182.38 GB': ProbeResult(200, 'json-without-authentication'),
			'香港原生IP-1|勿跑大流量': ProbeResult(403, 'cloudflare-challenge'),
		},
	)

	assert (
		probe_nodes(
			'http://controller',
			'CHECKIN',
			'http://proxy',
			'https://linux.do/session/current.json',
			'cookie',
			provider='subscription',
		)
		== '香港原生IP-1|勿跑大流量'
	)


def test_probe_nodes_uses_browser_verify_when_enabled(monkeypatch) -> None:
	nodes = ['剩余流量：182.38 GB', '香港原生IP-1|勿跑大流量', '韩国']
	monkeypatch.setattr(
		'scripts.probe_mihomo_nodes._wait_for_candidates',
		lambda *_args, **_kwargs: (nodes, nodes[0]),
	)
	monkeypatch.setattr(
		'scripts.probe_mihomo_nodes._probe_node',
		lambda *_args, **_kwargs: pytest.fail('HTTP fallback should not run when browser probe clears Cloudflare'),
	)
	seen: list[list[str]] = []

	def fake_browser_probe(_ctrl, _group, _proxy, candidates, *, switch_timeout):
		seen.append(candidates)
		return '韩国'

	assert (
		probe_nodes(
			'http://controller',
			'CHECKIN',
			'http://proxy',
			'https://linux.do/session/current.json',
			'cookie',
			browser_verify=True,
			browser_probe_fn=fake_browser_probe,
		)
		== '韩国'
	)
	assert seen == [['香港原生IP-1|勿跑大流量', '韩国']]
