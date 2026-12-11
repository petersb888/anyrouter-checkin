import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import checkin
from checkin import (
	format_balance_snapshot_notification,
	generate_balance_hash,
	get_user_info_after_check_in,
	select_notification_content,
	should_notify_check_in_failure,
	should_notify_check_in_reward,
)


def test_balance_hash_changes_when_quota_changes():
	before = {'account_1': {'quota': 100.0, 'used': 20.0}}
	after = {'account_1': {'quota': 125.0, 'used': 20.0}}

	assert generate_balance_hash(before) != generate_balance_hash(after)


def test_balance_hash_ignores_used_quota_changes():
	before = {'account_1': {'quota': 100.0, 'used': 20.0}}
	after = {'account_1': {'quota': 100.0, 'used': 21.0}}

	assert generate_balance_hash(before) == generate_balance_hash(after)


def test_balance_hash_is_stable_for_equivalent_balances():
	left = {
		'account_2': {'quota': 50.0, 'used': 1.0},
		'account_1': {'quota': 100.0, 'used': 20.0},
	}
	right = {
		'account_1': {'used': 20.0, 'quota': 100.0},
		'account_2': {'used': 1.0, 'quota': 50.0},
	}

	assert generate_balance_hash(left) == generate_balance_hash(right)


def test_check_in_reward_notifies_when_quota_increases():
	assert should_notify_check_in_reward({'balance_change': 25.0}) is True


def test_check_in_reward_skips_when_quota_is_same():
	assert should_notify_check_in_reward({'balance_change': 0}) is False


def test_check_in_reward_skips_when_quota_decreases():
	assert should_notify_check_in_reward({'balance_change': -5.0}) is False


def test_check_in_failure_notifies():
	assert should_notify_check_in_failure(False) is True


def test_successful_check_in_does_not_notify_as_failure():
	assert should_notify_check_in_failure(True) is False


def test_failure_notification_takes_priority_over_reward_notification():
	title, content = select_notification_content(['[FAIL] AnyRouter HTTP 403'], ['[SUCCESS] 无名公益站 +$25'])

	assert title == '签到失败告警'
	assert content == ['[FAIL] AnyRouter HTTP 403']


def test_reward_notification_is_selected_without_failures():
	title, content = select_notification_content([], ['[SUCCESS] 无名公益站 +$25'])

	assert title == '签到奖励通知'
	assert content == ['[SUCCESS] 无名公益站 +$25']


def test_balance_snapshot_notification_is_selected_without_reward_or_failure():
	title, content = select_notification_content([], [], ['[BALANCE] APIChatGPT'])

	assert title == '余额变化通知'
	assert content == ['[BALANCE] APIChatGPT']


def test_reward_and_balance_notifications_are_combined():
	title, content = select_notification_content(['[FAIL] none'], ['[SUCCESS] AnyRouter'], ['[BALANCE] APIChatGPT'])

	assert title == '签到失败告警'
	assert content == ['[FAIL] none']

	title, content = select_notification_content([], ['[SUCCESS] AnyRouter'], ['[BALANCE] APIChatGPT'])

	assert title == '签到结果通知'
	assert content == ['[SUCCESS] AnyRouter', '[BALANCE] APIChatGPT']


def test_balance_snapshot_notification_mentions_delayed_settlement():
	content = format_balance_snapshot_notification(
		{
			'name': 'APIChatGPT',
			'after_quota': 2.87,
			'after_used': 0.0,
		}
	)

	assert '延迟到账' in content
	assert '当前余额: $2.87' in content


def test_account_check_in_delay_sleeps_only_when_configured(monkeypatch):
	sleep_calls = []

	async def fake_sleep(delay):
		sleep_calls.append(delay)

	monkeypatch.setattr(checkin.asyncio, 'sleep', fake_sleep)

	account = checkin.AccountConfig(cookies=None, name='APIChatGPT', delay_seconds=60)
	asyncio.run(checkin.wait_before_account_check_in(account, 'APIChatGPT'))
	assert sleep_calls == [60]

	sleep_calls.clear()
	account.delay_seconds = 0
	asyncio.run(checkin.wait_before_account_check_in(account, 'APIChatGPT'))
	assert sleep_calls == []


def test_apichatgpt_balance_polling_waits_for_delayed_settlement(monkeypatch):
	before = {
		'success': True,
		'quota': 1.45,
		'used_quota': 0.0,
		'display': ':money: Current balance: $1.45, Used: $0.0',
	}
	responses = iter(
		[
			{
				'success': True,
				'quota': 1.45,
				'used_quota': 0.0,
				'display': ':money: Current balance: $1.45, Used: $0.0',
			},
			{
				'success': True,
				'quota': 2.87,
				'used_quota': 0.0,
				'display': ':money: Current balance: $2.87, Used: $0.0',
			},
		]
	)
	headers_seen = []
	sleep_calls = []

	def fake_get_user_info(_client, headers, _url):
		headers_seen.append(headers)
		return next(responses)

	monkeypatch.setattr(checkin, 'get_user_info', fake_get_user_info)
	monkeypatch.setattr(checkin.time, 'sleep', sleep_calls.append)

	result = get_user_info_after_check_in(
		client=object(),
		headers={'User-Agent': 'test'},
		user_info_url='https://example.test/api/user/self',
		account_name='APIChatGPT',
		provider_config=SimpleNamespace(name='apichatgpt'),
		user_info_before=before,
	)

	assert result['quota'] == 2.87
	assert sleep_calls == [checkin.APICHATGPT_BALANCE_SETTLEMENT_DELAY_SECONDS]
	assert headers_seen[-1]['Cache-Control'] == 'no-cache, no-store'
	assert headers_seen[-1]['Pragma'] == 'no-cache'


def test_non_apichatgpt_balance_polling_is_not_delayed(monkeypatch):
	after = {
		'success': True,
		'quota': 1.45,
		'used_quota': 0.0,
		'display': ':money: Current balance: $1.45, Used: $0.0',
	}
	sleep_calls = []

	monkeypatch.setattr(checkin, 'get_user_info', lambda *_args, **_kwargs: after)
	monkeypatch.setattr(checkin.time, 'sleep', sleep_calls.append)

	result = get_user_info_after_check_in(
		client=object(),
		headers={},
		user_info_url='https://example.test/api/user/self',
		account_name='AnyRouter',
		provider_config=SimpleNamespace(name='anyrouter'),
		user_info_before=after,
	)

	assert result == after
	assert sleep_calls == []


def test_prepare_cookies_prefers_fresh_waf_cookies_over_stale_user_cookies(monkeypatch):
	async def fake_waf(*_args, **_kwargs):
		return {'acw_tc': 'fresh-acw', 'acw_sc__v2': 'fresh-sc'}

	monkeypatch.setattr(checkin, 'get_waf_cookies_with_browser', fake_waf)
	provider = SimpleNamespace(
		domain='https://anyrouter.top',
		login_path='/sign-in',
		waf_cookie_names=['acw_tc', 'acw_sc__v2'],
		use_proxy=False,
		needs_waf_cookies=lambda: True,
	)

	merged = asyncio.run(
		checkin.prepare_cookies(
			'AnyRouter',
			provider,
			{'acw_tc': 'stale-acw', 'session': 'user-sess'},
		)
	)

	assert merged == {'acw_tc': 'fresh-acw', 'acw_sc__v2': 'fresh-sc', 'session': 'user-sess'}


def test_check_in_account_with_access_token_uses_bearer_auth_and_waf_cookies(monkeypatch):
	async def fake_waf(*_args, **_kwargs):
		return {'acw_tc': 'waf1', 'cdn_sec_tc': 'waf2', 'acw_sc__v2': 'waf3'}

	captured = {}

	def fake_run(all_cookies, account, account_name, provider_config, **kwargs):
		captured['cookies'] = all_cookies
		captured['access_token_override'] = kwargs.get('access_token_override')
		return True, {'success': True, 'quota': 100.0}, {'success': True, 'quota': 125.0}

	monkeypatch.setattr(checkin, 'get_waf_cookies_with_browser', fake_waf)
	monkeypatch.setattr(checkin, 'run_check_in_requests', fake_run)

	app_config = checkin.AppConfig.load_from_env()
	account = checkin.AccountConfig(cookies=None, provider='anyrouter', name='AnyRouter', access_token='nap_abc123')

	ok, before, after = asyncio.run(checkin.check_in_account(account, 0, app_config))

	assert ok is True
	assert captured['cookies'] == {'acw_tc': 'waf1', 'cdn_sec_tc': 'waf2', 'acw_sc__v2': 'waf3'}
	assert captured['access_token_override'] == 'nap_abc123'


def test_agentrouter_browser_login_skips_redundant_waf_precheck(monkeypatch):
	waf_calls = []

	async def fake_waf(*args, **kwargs):
		waf_calls.append((args, kwargs))
		return {'acw_tc': 'waf'}

	async def fake_browser_login(*_args, **_kwargs):
		return checkin.BrowserLoginResult(cookies={'session': 'sess'}, api_user='123')

	monkeypatch.setattr(checkin, 'get_waf_cookies_with_browser', fake_waf)
	monkeypatch.setattr(checkin, 'login_with_credentials', fake_browser_login)
	monkeypatch.setattr(checkin, 'run_check_in_requests', lambda *_a, **_kw: (True, None, None))

	app_config = checkin.AppConfig.load_from_env()
	account = checkin.AccountConfig(
		cookies=None,
		provider='agentrouter',
		name='AgentRouter',
		email='user@example.com',
		password='secret',
	)

	ok, _, _ = asyncio.run(checkin.check_in_account(account, 0, app_config))

	assert ok is True
	assert waf_calls == []


def test_run_check_in_requests_sends_bearer_authorization_for_access_token(monkeypatch):
	requests_seen = []

	class FakeResp:
		def __init__(self, status_code, data):
			self.status_code = status_code
			self._data = data
			self.text = str(data)

		def json(self):
			return self._data

	class FakeClient:
		def __init__(self, **_kwargs):
			self.cookies = {}

		def __enter__(self):
			return self

		def __exit__(self, *_args):
			return None

		def get(self, url, **kwargs):
			requests_seen.append(('GET', url, kwargs['headers']))
			return FakeResp(200, {'success': True, 'data': {'quota': 50000000, 'used_quota': 0}})

		def post(self, url, **kwargs):
			requests_seen.append(('POST', url, kwargs['headers']))
			return FakeResp(200, {'success': True, 'message': 'Check-in successful'})

	monkeypatch.setattr(checkin.httpx, 'Client', FakeClient)

	provider = checkin.AppConfig.load_from_env().providers['anyrouter']
	account = checkin.AccountConfig(cookies=None, provider='anyrouter', name='AnyRouter', access_token='nap_token_123')

	ok, before, after = checkin.run_check_in_requests(
		{'acw_tc': 'waf'},
		account,
		'AnyRouter',
		provider,
		access_token_override='nap_token_123',
	)

	assert ok is True
	assert before['quota'] == 100.0
	assert after['quota'] == 100.0
	assert requests_seen[0][0] == 'GET'
	assert requests_seen[0][2]['Authorization'] == 'Bearer nap_token_123'
	assert 'new-api-user' not in requests_seen[0][2]
	assert requests_seen[1][0] == 'POST'
	assert requests_seen[1][1] == 'https://anyrouter.top/api/user/checkin'
	assert requests_seen[1][2]['Authorization'] == 'Bearer nap_token_123'


def test_agentrouter_uses_browser_profile_when_http_user_info_hits_aliyun_waf(monkeypatch):
	import json as _json

	class FakeWafResp:
		status_code = 200
		text = '<!doctype html><meta name="aliyun_waf_aa" content="x">'

		def json(self):
			raise _json.JSONDecodeError('Expecting value', self.text, 0)

	class FakeClient:
		def __init__(self, **_kwargs):
			self.cookies = {}

		def __enter__(self):
			return self

		def __exit__(self, *_args):
			return None

		def get(self, _url, **_kwargs):
			return FakeWafResp()

	monkeypatch.setattr(checkin.httpx, 'Client', FakeClient)

	provider = checkin.AppConfig.load_from_env().providers['agentrouter']
	account = checkin.AccountConfig(cookies=None, provider='agentrouter', name='AgentRouter', email='u@e.com', password='pw')
	browser_info = checkin._build_user_info_snapshot({'quota': 5000000, 'used_quota': 1000000})

	ok, before, after = checkin.run_check_in_requests(
		{'acw_tc': 'waf', 'session': 'sess'},
		account,
		'AgentRouter',
		provider,
		api_user_override='1234',
		browser_user_info=browser_info,
		use_proxy=True,
	)

	assert ok is True
	assert before == browser_info
	assert after == browser_info
