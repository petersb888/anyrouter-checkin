#!/usr/bin/env python3
"""
AnyRouter.top 自动签到脚本
"""

import asyncio
import hashlib
import json
import os
import sys
import time
from datetime import datetime

if hasattr(sys.stdout, 'reconfigure'):
	sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, 'reconfigure'):
	sys.stderr.reconfigure(line_buffering=True)

import httpx
from cloakbrowser import launch_async
from dotenv import load_dotenv

from utils.auth import CredentialLoginResult, login_with_api_credentials, refresh_access_token
from utils.browser import (
	BrowserLoginResult,
	has_session_cookie,
	is_logged_in,
	launch_login_context,
	load_browser_login_settings,
	login_with_email_form,
	navigate_login_page,
	prepare_browser_page,
	save_login_screenshot,
	take_pending_screenshots,
	verify_browser_login,
	wait_for_waf_ready,
)
from utils.config import (
	AccountConfig,
	AppConfig,
	filter_disabled_providers,
	load_accounts_config,
	load_disabled_providers,
	select_accounts_for_target,
)
from utils.debug import debug_print, is_debug_enabled
from utils.notify import notify
from utils.proxy import get_playwright_proxy, get_proxy_server

load_dotenv()

BALANCE_HASH_FILE = 'balance_hash.txt'
APICHATGPT_BALANCE_SETTLEMENT_RETRIES = 5
APICHATGPT_BALANCE_SETTLEMENT_DELAY_SECONDS = 1


def load_balance_hash():
	"""加载余额hash"""
	try:
		if os.path.exists(BALANCE_HASH_FILE):
			with open(BALANCE_HASH_FILE, 'r', encoding='utf-8') as f:
				return f.read().strip()
	except Exception:  # nosec B110
		pass
	return None


def save_balance_hash(balance_hash):
	"""保存余额hash"""
	try:
		with open(BALANCE_HASH_FILE, 'w', encoding='utf-8') as f:
			f.write(balance_hash)
	except Exception as e:
		print(f'Warning: Failed to save balance hash: {e}')


def generate_balance_hash(balances):
	"""生成余额数据的hash"""
	simple_balances = {k: {'quota': v.get('quota')} for k, v in balances.items()} if balances else {}
	balance_json = json.dumps(simple_balances, sort_keys=True, separators=(',', ':'))
	return hashlib.sha256(balance_json.encode('utf-8')).hexdigest()[:16]


def should_notify_balance_change(last_balance_hash: str | None, current_balance_hash: str | None) -> bool:
	"""Only notify after a saved baseline exists and the balance snapshot changed."""
	return bool(last_balance_hash and current_balance_hash and current_balance_hash != last_balance_hash)


def should_notify_check_in_reward(detail: dict) -> bool:
	"""Notify only when this check-in increases the current balance."""
	return detail.get('balance_change', 0) > 0


def should_notify_check_in_failure(success: bool) -> bool:
	"""Notify when check-in failed, including expired cookies or auth failures."""
	return not success


def select_notification_content(
	failure_notification_content: list[str],
	reward_notification_content: list[str],
	balance_notification_content: list[str] | None = None,
) -> tuple[str, list[str]]:
	"""Make failures unmissable when a mixed account run has both outcomes."""
	if failure_notification_content:
		return '签到失败告警', failure_notification_content
	if reward_notification_content:
		if balance_notification_content:
			return '签到结果通知', reward_notification_content + balance_notification_content
		return '签到奖励通知', reward_notification_content
	if balance_notification_content:
		return '余额变化通知', balance_notification_content
	return '', []


def parse_cookies(cookies_data):
	"""解析 cookies 数据"""
	if isinstance(cookies_data, dict):
		return cookies_data

	if isinstance(cookies_data, str):
		cookies_dict = {}
		for cookie in cookies_data.split(';'):
			if '=' in cookie:
				key, value = cookie.strip().split('=', 1)
				cookies_dict[key] = value
		return cookies_dict
	return {}


async def get_waf_cookies_with_browser(
	account_name: str,
	login_url: str,
	required_cookies: list[str],
	*,
	use_proxy: bool = False,
):
	"""使用浏览器获取 WAF cookies"""
	print(f'[PROCESSING] {account_name}: Starting browser to get WAF cookies...')

	launch_kwargs: dict = {'headless': True}
	proxy = get_playwright_proxy(use_proxy=use_proxy)
	if proxy:
		launch_kwargs['proxy'] = proxy
	browser = await launch_async(**launch_kwargs)

	try:
		page = await browser.new_page()
		await prepare_browser_page(page)
		print(f'[PROCESSING] {account_name}: Access login page to get initial cookies...')

		await page.goto(login_url, wait_until='domcontentloaded')
		await wait_for_waf_ready(page)

		cookies = await page.context.cookies()

		waf_cookies = {}
		for cookie in cookies:
			cookie_name = cookie.get('name')
			cookie_value = cookie.get('value')
			if cookie_name in required_cookies and cookie_value is not None:
				waf_cookies[cookie_name] = cookie_value

		print(f'[INFO] {account_name}: Got {len(waf_cookies)} WAF cookies')

		missing_cookies = [c for c in required_cookies if c not in waf_cookies]

		if missing_cookies:
			print(f'[FAILED] {account_name}: Missing WAF cookies: {missing_cookies}')
			await browser.close()
			return None

		print(f'[SUCCESS] {account_name}: Successfully got all WAF cookies')
		await browser.close()
		return waf_cookies

	except Exception as e:
		print(f'[FAILED] {account_name}: Error occurred while getting WAF cookies: {e}')
		await browser.close()
		return None


async def login_with_credentials(
	account_name: str,
	provider_config,
	provider_name: str,
	email: str,
	password: str,
) -> BrowserLoginResult | None:
	"""使用邮箱密码通过浏览器登录，返回 cookies 与拦截到的 api user id。"""
	print(f'[PROCESSING] {account_name}: Logging in with email/password...')

	login_url = f'{provider_config.domain}{provider_config.login_path}'
	settings = load_browser_login_settings(
		account_name,
		provider_name,
		persist_profile=provider_config.persist_profile,
	)
	timeout_ms = settings.wait_timeout_ms

	debug_print(
		f'[INFO] {account_name}: Browser profile={settings.profile_dir}, '
		f'persist={settings.persist_profile}, headless={settings.headless}, '
		f'humanize={settings.humanize}, timeout={timeout_ms}ms'
	)

	print(
		f'[INFO] {account_name}: Provider proxy={"enabled" if provider_config.use_proxy else "disabled"} '
		f'({provider_name})'
	)

	try:
		context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
	except Exception as e:
		print(f'[FAILED] {account_name}: Browser launch failed: {e}')
		return None

	page = None
	try:
		page = await context.new_page()
		await prepare_browser_page(page)
		await navigate_login_page(
			page,
			login_url,
			timeout_ms,
			provider=provider_name,
			account_name=account_name,
		)

		if not await is_logged_in(page):
			if await has_session_cookie(page):
				print(f'[WARN] {account_name}: Stale session cookie on login page, forcing email login')
			await save_login_screenshot(page, provider_name, account_name, 'before-email-login')
			await login_with_email_form(
				page,
				email,
				password,
				timeout_ms,
				provider=provider_name,
				account_name=account_name,
			)
		else:
			print(f'[INFO] {account_name}: Browser profile already logged in')

		console_url = f'{provider_config.domain}/console'
		user_profile = await verify_browser_login(page, console_url, timeout_ms)
		if not user_profile:
			cookies = await context.cookies()
			cookie_names = [c.get('name') for c in cookies if c.get('name')]
			print(f'[FAILED] {account_name}: Login failed - /api/user/self not verified')
			debug_print(f'[INFO] {account_name}: Current URL: {page.url}')
			debug_print(f'[INFO] {account_name}: Got cookies: {cookie_names}')
			await save_login_screenshot(page, provider_name, account_name, 'not-authenticated')
			await context.close()
			return None

		cookies = await context.cookies()
		all_cookies = {
			cookie.get('name'): cookie.get('value') for cookie in cookies if cookie.get('name') and cookie.get('value')
		}
		api_user = str(user_profile['id']) if user_profile.get('id') is not None else None

		success_msg = f'[SUCCESS] {account_name}: Login successful, got {len(all_cookies)} cookies'
		if is_debug_enabled() and api_user:
			success_msg += f', api_user={api_user}'
		print(success_msg)
		await context.close()
		return BrowserLoginResult(cookies=all_cookies, api_user=api_user, user_profile=user_profile)

	except Exception as e:
		print(f'[FAILED] {account_name}: Error during login: {e}')
		if page is not None:
			await save_login_screenshot(page, provider_name, account_name, 'login-error')
		await context.close()
		return None


def _build_user_info_snapshot(user_data: object) -> dict | None:
	"""将服务端或浏览器登录返回的用户资料转为统一余额快照。"""
	if not isinstance(user_data, dict):
		return None
	if user_data.get('quota') is None and user_data.get('used_quota') is None:
		return None
	quota = round((user_data.get('quota') or 0) / 500000, 2)
	used_quota = round((user_data.get('used_quota') or 0) / 500000, 2)
	return {
		'success': True,
		'quota': quota,
		'used_quota': used_quota,
		'display': f':money: Current balance: ${quota}, Used: ${used_quota}',
	}


def _is_waf_html_response(status_code: int, text: str) -> bool:
	lower = text.lstrip().lower()
	return status_code in (200, 403) and (
		'aliyun_waf' in lower or '滑动验证' in lower or lower.startswith('<!doctype') or lower.startswith('<html')
	)


def get_user_info(client, headers, user_info_url: str):
	"""获取用户信息"""
	try:
		response = client.get(user_info_url, headers=headers, timeout=30)

		if response.status_code == 200:
			try:
				data = response.json()
			except ValueError:
				waf_blocked = _is_waf_html_response(response.status_code, response.text)
				snippet = ' '.join(response.text.split())[:160]
				return {
					'success': False,
					'waf_blocked': waf_blocked,
					'error': f'Failed to get user info: HTTP {response.status_code} non-JSON response - {snippet}',
				}
			if data.get('success'):
				snapshot = _build_user_info_snapshot(data.get('data', {}))
				if snapshot is not None:
					return snapshot
		# 失败响应只含错误说明，不含凭证，打印片段便于定位 401 原因。
		snippet = ' '.join(response.text.split())[:160]
		error = f'Failed to get user info: HTTP {response.status_code}'
		if snippet:
			error = f'{error} - {snippet}'
		return {'success': False, 'waf_blocked': _is_waf_html_response(response.status_code, response.text), 'error': error}
	except Exception as e:
		return {'success': False, 'error': f'Failed to get user info: {str(e)[:50]}...'}


def get_user_info_after_check_in(
	client,
	headers,
	user_info_url: str,
	account_name: str,
	provider_config,
	user_info_before: dict | None,
):
	"""读取签到后的余额，兼容 APIChatGPT 的延迟到账。

	APIChatGPT 的签到接口会先返回成功，余额写入随后才可在 ``/api/user/self``
	读到。若立即查询，可能得到签到前的余额，导致奖励通知被错误跳过。
	"""
	request_headers = headers
	if provider_config.name == 'apichatgpt':
		request_headers = {
			**headers,
			'Cache-Control': 'no-cache, no-store',
			'Pragma': 'no-cache',
		}
	user_info_after = get_user_info(client, request_headers, user_info_url)
	if provider_config.name != 'apichatgpt':
		if user_info_after and user_info_after.get('success'):
			print(f'[INFO] {account_name}: Balance after check-in: {user_info_after["display"]}')
		return user_info_after

	if not (
		user_info_before and user_info_before.get('success') and user_info_after and user_info_after.get('success')
	):
		if user_info_after and user_info_after.get('success'):
			print(f'[INFO] {account_name}: Balance after check-in: {user_info_after["display"]}')
		return user_info_after

	before_quota = user_info_before.get('quota')
	for attempt in range(APICHATGPT_BALANCE_SETTLEMENT_RETRIES):
		after_quota = user_info_after.get('quota')
		if after_quota != before_quota:
			break
		print(
			f'[INFO] {account_name}: Balance unchanged immediately after check-in; '
			f'retrying ({attempt + 1}/{APICHATGPT_BALANCE_SETTLEMENT_RETRIES})'
		)
		time.sleep(APICHATGPT_BALANCE_SETTLEMENT_DELAY_SECONDS)
		user_info_after = get_user_info(client, request_headers, user_info_url)
		if not user_info_after or not user_info_after.get('success'):
			break

	if user_info_after and user_info_after.get('success'):
		print(f'[INFO] {account_name}: Balance after check-in: {user_info_after["display"]}')
	return user_info_after


async def prepare_cookies(account_name: str, provider_config, user_cookies: dict) -> dict | None:
	"""准备请求所需的 cookies（可能包含 WAF cookies）"""
	waf_cookies = {}

	if provider_config.needs_waf_cookies():
		login_url = f'{provider_config.domain}{provider_config.login_path}'
		waf_cookies = await get_waf_cookies_with_browser(
			account_name,
			login_url,
			provider_config.waf_cookie_names,
			use_proxy=provider_config.use_proxy,
		)
		if not waf_cookies:
			print(f'[FAILED] {account_name}: Unable to get WAF cookies')
			return None
	else:
		print(f'[INFO] {account_name}: Bypass WAF not required, using user cookies directly')

	return {**user_cookies, **waf_cookies}


def execute_check_in(client, account_name: str, provider_config, headers: dict):
	"""执行签到请求"""
	print(f'[NETWORK] {account_name}: Executing check-in')

	checkin_headers = headers.copy()
	checkin_headers.update({'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest'})

	sign_in_url = f'{provider_config.domain}{provider_config.sign_in_path}'
	response = client.post(sign_in_url, headers=checkin_headers, timeout=30)

	print(f'[RESPONSE] {account_name}: Response status code {response.status_code}')

	if response.status_code == 200:
		try:
			result = response.json()
			if result.get('ret') == 1 or result.get('code') == 0 or result.get('success'):
				print(f'[SUCCESS] {account_name}: Check-in successful!')
				return True
			else:
				error_msg = result.get('msg', result.get('message', 'Unknown error'))
				already_checked_keywords = ['已经签到', '已签到', '重复签到', 'already checked', 'already signed']
				if any(keyword in error_msg.lower() for keyword in already_checked_keywords):
					print(f'[SUCCESS] {account_name}: Already checked in today')
					return True
				print(f'[FAILED] {account_name}: Check-in failed - {error_msg}')
				return False
		except json.JSONDecodeError:
			if 'success' in response.text.lower():
				print(f'[SUCCESS] {account_name}: Check-in successful!')
				return True
			else:
				print(f'[FAILED] {account_name}: Check-in failed - Invalid response format')
				return False
	else:
		snippet = ' '.join(response.text.split())[:160]
		error_detail = f'HTTP {response.status_code}' + (f' - {snippet}' if snippet else '')
		print(f'[FAILED] {account_name}: Check-in failed - {error_detail}')
		return False


def format_check_in_notification(detail: dict) -> str:
	"""格式化签到通知消息"""
	lines = [
		f'[CHECK-IN] {detail["name"]}',
		'  ━━━━━━━━━━━━━━━━━━━━',
		'  签到前',
		f'     余额: ${detail["before_quota"]:.2f}  |  累计消耗: ${detail["before_used"]:.2f}',
		'  签到后',
		f'     余额: ${detail["after_quota"]:.2f}  |  累计消耗: ${detail["after_used"]:.2f}',
	]

	has_reward = detail['check_in_reward'] != 0
	has_usage = detail['usage_increase'] != 0

	if has_reward or has_usage:
		lines.append('  ━━━━━━━━━━━━━━━━━━━━')

		if not has_reward and has_usage:
			lines.append('  今日已签到（期间有使用）')

		if has_reward:
			lines.append(f'  签到获得: +${detail["check_in_reward"]:.2f}')

		if has_usage:
			lines.append(f'  期间消耗: ${detail["usage_increase"]:.2f}')

		if detail['balance_change'] != 0:
			change_symbol = '+' if detail['balance_change'] > 0 else ''
			lines.append(f'  余额变化: {change_symbol}${detail["balance_change"]:.2f}')
	else:
		lines.extend(['  ━━━━━━━━━━━━━━━━━━━━', '  今日已签到，无变化'])

	return '\n'.join(lines)


def format_balance_snapshot_notification(detail: dict) -> str:
	"""格式化延迟到账或外部余额变化通知。"""
	return '\n'.join(
		[
			f'[BALANCE] {detail["name"]}',
			'  ━━━━━━━━━━━━━━━━━━━━',
			'  检测到余额已更新（可能是签到延迟到账）',
			f'  当前余额: ${detail["after_quota"]:.2f}',
			f'  累计消耗: ${detail["after_used"]:.2f}',
		]
	)


async def wait_before_account_check_in(account: AccountConfig, account_name: str) -> None:
	"""按账号配置错开签到开始时间。"""
	if account.delay_seconds <= 0:
		return
	print(f'[WAIT] {account_name}: Delaying check-in for {account.delay_seconds}s')
	await asyncio.sleep(account.delay_seconds)


async def check_in_account(account: AccountConfig, account_index: int, app_config: AppConfig):
	"""为单个账号执行签到操作"""
	account_name = account.get_display_name(account_index)
	print(f'\n[PROCESSING] Starting to process {account_name}')

	provider_config = app_config.get_provider(account.provider)
	if not provider_config:
		print(f'[FAILED] {account_name}: Provider "{account.provider}" not found in configuration')
		return False, None, None

	print(f'[INFO] {account_name}: Using provider "{account.provider}" ({provider_config.domain})')

	# 认证优先级：个人访问令牌 (access_token) -> 邮箱/用户名密码 -> Cookie
	all_cookies: dict | None = None
	resolved_api_user: str | None = None
	resolved_access_token: str | None = None
	browser_user_info: dict | None = None
	auth_method = None
	if account.has_access_token():
		print(f'[INFO] {account_name}: Using configured access_token (Bearer auth)...')
		all_cookies = await prepare_cookies(account_name, provider_config, {})
		if all_cookies is None:
			return False, None, None
		resolved_access_token = account.access_token
		auth_method = 'access token'
	elif account.has_login_credentials():
		print(f'[INFO] {account_name}: Attempting email/password login (priority)...')
		assert account.email is not None and account.password is not None
		login_result: CredentialLoginResult | BrowserLoginResult | None
		if provider_config.login_api_path:
			# 有 WAF 保护的站点连登录接口都会被拦截，需先用浏览器取得放行 cookie。
			seed_cookies = None
			if provider_config.needs_waf_cookies():
				seed_cookies = await get_waf_cookies_with_browser(
					account_name,
					f'{provider_config.domain}{provider_config.login_path}',
					provider_config.waf_cookie_names or [],
					use_proxy=provider_config.use_proxy,
				)
				if not seed_cookies:
					print(f'[FAILED] {account_name}: Unable to get WAF cookies for credential login')
					return False, None, None
			login_result = await login_with_api_credentials(
				provider_config.domain,
				provider_config.login_api_path,
				provider_config.user_info_path,
				account.email,
				account.password,
				account_name=account_name,
				use_proxy=provider_config.use_proxy,
				api_user_key=provider_config.api_user_key,
				seed_cookies=seed_cookies,
			)
		else:
			# 真实浏览器登录流程会自行通过 WAF 挑战，避免提前启动无头浏览器重复触发限流。
			login_result = await login_with_credentials(
				account_name,
				provider_config,
				account.provider,
				account.email,
				account.password,
			)
		if login_result:
			all_cookies = login_result.cookies
			resolved_api_user = login_result.api_user
			resolved_access_token = getattr(login_result, 'access_token', None)
			browser_user_info = _build_user_info_snapshot(getattr(login_result, 'user_profile', None))
			auth_method = 'email/password'
		else:
			print(f'[FAILED] {account_name}: Email/password login failed, will not use stale session cookies')
			return False, None, None
	else:
		user_cookies = parse_cookies(account.cookies)
		if not user_cookies:
			print(f'[FAILED] {account_name}: Invalid configuration format')
			return False, None, None
		if (
			provider_config.name == 'anyrouter'
			and 'new_api_has_session' in user_cookies
			and 'session' not in user_cookies
			and 'new_api_refresh' not in user_cookies
		):
			print(
				f'[WARN] {account_name}: Cookies contain only new_api_has_session without new_api_refresh; '
				'configure access_token (Security -> Access Tokens) or username/email + password'
			)
		all_cookies = await prepare_cookies(account_name, provider_config, user_cookies)
		auth_method = 'session cookies'

	if all_cookies is None or (not all_cookies and not resolved_access_token):
		return False, None, None

	print(f'[AUTH] {account_name}: Using auth method -> {auth_method}')

	return run_check_in_requests(
		all_cookies,
		account,
		account_name,
		provider_config,
		api_user_override=resolved_api_user,
		access_token_override=resolved_access_token,
		browser_user_info=browser_user_info,
		use_proxy=provider_config.use_proxy,
	)


def run_check_in_requests(
	all_cookies: dict,
	account: AccountConfig,
	account_name: str,
	provider_config,
	*,
	api_user_override: str | None = None,
	access_token_override: str | None = None,
	browser_user_info: dict | None = None,
	use_proxy: bool = False,
) -> tuple[bool, dict | None, dict | None]:
	"""执行 HTTP 签到请求（同步，避免在 async 上下文中使用阻塞 httpx）。"""
	try:
		client_kwargs: dict = {'http2': True, 'timeout': 30.0}
		proxy_url = get_proxy_server(use_proxy=use_proxy)
		if proxy_url:
			client_kwargs['proxy'] = proxy_url
			if is_debug_enabled():
				print(f'[INFO] {account_name}: HTTP client proxy enabled: {proxy_url}')
			else:
				print(f'[INFO] {account_name}: HTTP client proxy enabled')
		elif use_proxy:
			print(f'[WARN] {account_name}: Provider requires proxy but CHECKIN_PROXY_URL is not set')

		with httpx.Client(**client_kwargs) as client:
			client.cookies.update(all_cookies)

			headers = {
				'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
				'Accept': 'application/json, text/plain, */*',
				'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
				'Accept-Encoding': 'gzip, deflate, br, zstd',
				'Referer': provider_config.domain,
				'Origin': provider_config.domain,
				'Connection': 'keep-alive',
				'Sec-Fetch-Dest': 'empty',
				'Sec-Fetch-Mode': 'cors',
				'Sec-Fetch-Site': 'same-origin',
			}

			access_token = access_token_override or account.access_token
			api_user = api_user_override or account.api_user
			if not access_token and 'new_api_refresh' in all_cookies:
				refreshed = refresh_access_token(
					client,
					provider_config.domain,
					headers,
					account_name=account_name,
				)
				if refreshed:
					access_token, refreshed_user = refreshed
					if not api_user and refreshed_user:
						api_user = refreshed_user

			if access_token:
				headers['Authorization'] = f'Bearer {access_token}'
			elif api_user:
				headers[provider_config.api_user_key] = api_user
			elif provider_config.requires_api_user:
				print(f'[WARN] {account_name}: Provider requires {provider_config.api_user_key}, but it is missing')

			user_info_url = f'{provider_config.domain}{provider_config.user_info_path}'
			user_info_before = get_user_info(client, headers, user_info_url)
			if user_info_before and user_info_before.get('success'):
				print(user_info_before['display'])
			elif user_info_before:
				print(user_info_before.get('error', 'Unknown error'))

			if provider_config.needs_manual_check_in():
				success = execute_check_in(client, account_name, provider_config, headers)
				user_info_after = get_user_info_after_check_in(
					client,
					headers,
					user_info_url,
					account_name,
					provider_config,
					user_info_before,
				)
				return success, user_info_before, user_info_after

			user_info_after = get_user_info(client, headers, user_info_url)
			if user_info_after and user_info_after.get('success'):
				print(f'[INFO] {account_name}: Check-in completed automatically (triggered by user info request)')
				return True, user_info_before, user_info_after
			if (
				browser_user_info
				and browser_user_info.get('success')
				and user_info_after
				and user_info_after.get('waf_blocked')
			):
				print(
					f'[INFO] {account_name}: Browser login check-in completed '
					'(/api/user/self HTTP query hit WAF; using verified browser profile)'
				)
				return True, browser_user_info, browser_user_info
			error = user_info_after.get('error', 'Unknown error') if user_info_after else 'Unknown error'
			print(f'[FAILED] {account_name}: Auto check-in failed - {error}')
			return False, user_info_before, user_info_after

	except Exception as e:
		print(f'[FAILED] {account_name}: Error occurred during check-in process - {str(e)[:50]}...')
		return False, None, None


def is_disabled_provider_target(target: str, disabled: set[str]) -> bool:
	"""Return True when CHECKIN_TARGET explicitly points to a disabled provider."""
	if not disabled:
		return False

	normalized = str(target or '').strip().lower().replace('_', '-')
	if not normalized or normalized in {
		'all',
		'all-providers',
		'non-apichatgpt',
		'non-api-chatgpt',
		'general',
	}:
		return False

	for name in disabled:
		if normalized == name:
			return True

		if normalized.startswith(name):
			remainder = normalized[len(name) :]
			if remainder.startswith('-') or remainder.isdigit():
				return True

	return False


async def main():
	"""主函数"""
	if is_debug_enabled():
		print('[INFO] DEBUG_MODE enabled')
		proxy_server = os.getenv('CHECKIN_PROXY_URL', '').strip()
		if proxy_server:
			print(f'[INFO] Proxy endpoint available: {proxy_server} (enabled per provider use_proxy)')
		else:
			print('[INFO] CHECKIN_PROXY_URL not set; providers with use_proxy=true will run without proxy')
	else:
		print('[INFO] Debug mode disabled (set DEBUG_MODE=true to enable screenshots and verbose logs)')

	print('[SYSTEM] Multi-provider auto check-in script started')
	print(f'[TIME] Execution time: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}')

	app_config = AppConfig.load_from_env()
	print(f'[INFO] Loaded {len(app_config.providers)} provider configuration(s)')
	if is_debug_enabled():
		for provider_name, provider in sorted(app_config.providers.items()):
			print(f'[INFO] Provider "{provider_name}": use_proxy={provider.use_proxy}')

	accounts = load_accounts_config()
	if not accounts:
		error_msg = '[FAILED] Unable to load account configuration, program exits'
		print(error_msg)
		notify.push_message('签到配置错误告警', error_msg, msg_type='text')
		sys.exit(1)

	checkin_target = os.getenv('CHECKIN_TARGET', 'all').strip() or 'all'
	disabled_providers = load_disabled_providers()
	if disabled_providers:
		print(f'[INFO] Disabled providers: {", ".join(sorted(disabled_providers))}')

	selected_accounts = select_accounts_for_target(accounts, checkin_target)
	if selected_accounts is None:
		if is_disabled_provider_target(checkin_target, disabled_providers):
			print(
				f'[INFO] CHECKIN_TARGET={checkin_target} refers to a provider disabled via '
				'DISABLED_PROVIDERS; exiting successfully'
			)
			sys.exit(0)

		error_msg = f'[FAILED] Invalid CHECKIN_TARGET: {checkin_target}'
		print(error_msg)
		notify.push_message('签到配置错误告警', error_msg, msg_type='text')
		sys.exit(1)
	if disabled_providers:
		enabled_accounts = filter_disabled_providers(selected_accounts, disabled_providers)
		skipped_count = len(selected_accounts) - len(enabled_accounts)
		if skipped_count:
			skipped_names = sorted(
				{
					str(account.provider).strip().lower()
					for account in selected_accounts
					if str(account.provider).strip().lower() in disabled_providers
				}
			)
			print(f'[INFO] Skipped disabled provider(s): {", ".join(skipped_names)} ({skipped_count} account(s))')
			if not enabled_accounts:
				print('[INFO] All selected accounts are disabled via DISABLED_PROVIDERS; exiting successfully')
				sys.exit(0)

		selected_accounts = enabled_accounts

	accounts = selected_accounts
	if not accounts:
		print(f'[INFO] CHECKIN_TARGET={checkin_target} selected no accounts; exiting successfully')
		sys.exit(0)

	print(f'[INFO] Check-in target: {checkin_target}')
	print(f'[INFO] Found {len(accounts)} account configurations')

	last_balance_hash = load_balance_hash()

	success_count = 0
	total_count = len(accounts)
	failure_notification_content = []
	reward_notification_content = []
	balance_notification_content = []
	current_balances = {}
	account_check_in_details = {}
	balance_changed = False
	balance_snapshot_changed = False

	for i, account in enumerate(accounts):
		account_key = f'account_{i + 1}'
		try:
			account_name = account.get_display_name(i)
			await wait_before_account_check_in(account, account_name)
			success, user_info_before, user_info_after = await check_in_account(account, i, app_config)
			if success:
				success_count += 1

			should_notify_this_account = False

			if should_notify_check_in_failure(success):
				should_notify_this_account = True
				account_name = account.get_display_name(i)
				print(f'[NOTIFY] {account_name} failed, will send a separate failure alert')

			if user_info_after and user_info_after.get('success'):
				current_quota = user_info_after['quota']
				current_used = user_info_after['used_quota']
				current_balances[account_key] = {'quota': current_quota, 'used': current_used}

				if user_info_before and user_info_before.get('success'):
					before_quota = user_info_before['quota']
					before_used = user_info_before['used_quota']
					after_quota = user_info_after['quota']
					after_used = user_info_after['used_quota']

					total_before = before_quota + before_used
					total_after = after_quota + after_used

					check_in_reward = total_after - total_before
					usage_increase = after_used - before_used
					balance_change = after_quota - before_quota

					account_check_in_details[account_key] = {
						'name': account.get_display_name(i),
						'before_quota': before_quota,
						'before_used': before_used,
						'after_quota': after_quota,
						'after_used': after_used,
						'check_in_reward': check_in_reward,
						'usage_increase': usage_increase,
						'balance_change': balance_change,
						'success': success,
					}

			if should_notify_this_account:
				account_name = account.get_display_name(i)
				status = '[SUCCESS]' if success else '[FAIL]'
				account_result = f'{status} {account_name}'
				if user_info_after and user_info_after.get('success'):
					account_result += f'\n{user_info_after["display"]}'
				elif user_info_after:
					account_result += f'\n{user_info_after.get("error", "Unknown error")}'
				failure_notification_content.append(account_result)

		except Exception as e:
			account_name = account.get_display_name(i)
			print(f'[FAILED] {account_name} processing exception: {e}')
			failure_notification_content.append(f'[FAIL] {account_name} exception: {str(e)[:200]}')

	current_balance_hash = generate_balance_hash(current_balances) if current_balances else None
	if current_balance_hash:
		if last_balance_hash is None:
			print('[INFO] First balance snapshot saved; notification skipped until balance changes')
		elif should_notify_balance_change(last_balance_hash, current_balance_hash):
			balance_snapshot_changed = True
			print('[INFO] Balance snapshot changed; preparing a balance-change notification')
		else:
			print('[INFO] No balance changes detected')

	for i, account in enumerate(accounts):
		account_key = f'account_{i + 1}'
		if account_key in account_check_in_details:
			detail = account_check_in_details[account_key]
			if should_notify_check_in_reward(detail):
				balance_changed = True
				account_name = detail['name']
				account_result = format_check_in_notification(detail)
				reward_notification_content.append(account_result)

	if balance_snapshot_changed:
		for detail in account_check_in_details.values():
			if detail.get('success') and not should_notify_check_in_reward(detail):
				balance_notification_content.append(format_balance_snapshot_notification(detail))

	notification_title, notification_content = select_notification_content(
		failure_notification_content,
		reward_notification_content,
		balance_notification_content,
	)
	need_notify = bool(notification_content)

	if failure_notification_content:
		print('[NOTIFY] Check-in failure detected, sending a separate failure alert')
	elif balance_changed:
		print('[NOTIFY] Check-in increased balance, will send notification')
	elif balance_notification_content:
		print('[NOTIFY] Balance snapshot changed, will send notification')
	else:
		print('[INFO] No balance increase or balance snapshot change, notification skipped')

	if current_balance_hash:
		save_balance_hash(current_balance_hash)

	if need_notify and notification_content:
		summary = [
			'[STATS] Check-in result statistics:',
			f'[SUCCESS] Success: {success_count}/{total_count}',
		]
		failed_count = total_count - success_count
		if failed_count:
			summary.append(f'[FAIL] Failed: {failed_count}/{total_count}')

		if success_count == total_count:
			summary.append('[SUCCESS] All accounts check-in successful!')
		elif success_count > 0:
			summary.append('[WARN] Some accounts check-in successful')
		else:
			summary.append('[ERROR] All accounts check-in failed')

		time_info = f'[TIME] Execution time: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}'

		notify_content = '\n\n'.join([time_info, '\n'.join(notification_content), '\n'.join(summary)])
		screenshot_paths = take_pending_screenshots() if is_debug_enabled() else []
		if screenshot_paths:
			github_run_id = os.getenv('GITHUB_RUN_ID', '').strip()
			github_repo = os.getenv('GITHUB_REPOSITORY', '').strip()
			screenshot_hint = f'[SCREENSHOT] {len(screenshot_paths)} debug screenshot(s) saved'
			if github_run_id and github_repo:
				run_url = f'https://github.com/{github_repo}/actions/runs/{github_run_id}'
				screenshot_hint += f'. Download artifact `checkin-screenshots-{github_run_id}` from: {run_url}'
			else:
				screenshot_hint += ' to `checkin_screenshots/`'
			notify_content += f'\n\n{screenshot_hint}'

		github_run_id = os.getenv('GITHUB_RUN_ID', '').strip()
		github_repo = os.getenv('GITHUB_REPOSITORY', '').strip()
		if github_run_id and github_repo:
			run_url = f'https://github.com/{github_repo}/actions/runs/{github_run_id}'
			notify_content += f'\n\n[LOG] Full log: {run_url}'

		print(notify_content)
		notify.push_message(notification_title, notify_content, msg_type='text')
		print(f'[NOTIFY] {notification_title} sent')
	else:
		print('[INFO] No check-in reward, failure, or delayed balance change detected, notification skipped')

	sys.exit(0 if success_count == total_count else 1)


def run_main():
	"""运行主函数的包装函数"""
	try:
		asyncio.run(main())
	except KeyboardInterrupt:
		print('\n[WARNING] Program interrupted by user')
		sys.exit(1)
	except Exception as e:
		print(f'\n[FAILED] Error occurred during program execution: {e}')
		sys.exit(1)


if __name__ == '__main__':
	run_main()
