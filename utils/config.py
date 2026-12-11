#!/usr/bin/env python3
"""
配置管理模块
"""

import json
import os
from dataclasses import dataclass
from typing import Dict, List, Literal


@dataclass
class ProviderConfig:
	"""Provider 配置"""

	name: str
	domain: str
	login_path: str = '/login'
	login_api_path: str | None = None
	sign_in_path: str | None = '/api/user/sign_in'
	user_info_path: str = '/api/user/self'
	api_user_key: str = 'new-api-user'
	requires_api_user: bool = True
	bypass_method: Literal['waf_cookies'] | None = None
	waf_cookie_names: List[str] | None = None
	use_proxy: bool = False
	persist_profile: bool = False

	def __post_init__(self):
		required_waf_cookies = set()
		if self.waf_cookie_names and isinstance(self.waf_cookie_names, List):
			for item in self.waf_cookie_names:
				name = '' if not item or not isinstance(item, str) else item.strip()
				if not name:
					print(f'[WARNING] Found invalid WAF cookie name: {item}')
					continue

				required_waf_cookies.add(name)

		if not required_waf_cookies:
			self.bypass_method = None

		self.waf_cookie_names = list(required_waf_cookies)

	@classmethod
	def from_dict(cls, name: str, data: dict, *, defaults: 'ProviderConfig | None' = None) -> 'ProviderConfig':
		"""从字典创建 ProviderConfig

		配置格式:
		- 基础: {"domain": "https://example.com"}
		- 完整: {"domain": "https://example.com", "login_path": "/login", "use_proxy": true, ...}
		"""
		default_use_proxy = defaults.use_proxy if defaults else False
		default_persist_profile = defaults.persist_profile if defaults else False
		return cls(
			name=name,
			domain=data['domain'],
			login_path=data.get('login_path', defaults.login_path if defaults else '/login'),
			login_api_path=data.get('login_api_path', defaults.login_api_path if defaults else None),
			sign_in_path=data.get('sign_in_path', defaults.sign_in_path if defaults else '/api/user/sign_in'),
			user_info_path=data.get('user_info_path', defaults.user_info_path if defaults else '/api/user/self'),
			api_user_key=data.get('api_user_key', defaults.api_user_key if defaults else 'new-api-user'),
			requires_api_user=data.get(
				'requires_api_user',
				defaults.requires_api_user if defaults else True,
			),
			bypass_method=data.get('bypass_method', defaults.bypass_method if defaults else None),
			waf_cookie_names=data.get('waf_cookie_names', defaults.waf_cookie_names if defaults else None),
			use_proxy=data.get('use_proxy', default_use_proxy),
			persist_profile=data.get('persist_profile', default_persist_profile),
		)

	def needs_waf_cookies(self) -> bool:
		"""判断是否需要获取 WAF cookies"""
		return self.bypass_method == 'waf_cookies'

	def needs_manual_check_in(self) -> bool:
		"""判断是否需要手动调用签到接口"""
		return self.sign_in_path is not None


@dataclass
class AppConfig:
	"""应用配置"""

	providers: Dict[str, ProviderConfig]

	@classmethod
	def load_from_env(cls) -> 'AppConfig':
		"""从环境变量加载配置"""
		providers = {
			'anyrouter': ProviderConfig(
				name='anyrouter',
				domain='https://anyrouter.top',
				login_path='/sign-in',
				login_api_path='/api/user/login',
				sign_in_path='/api/user/checkin',
				user_info_path='/api/user/self',
				api_user_key='new-api-user',
				requires_api_user=False,
				bypass_method='waf_cookies',
				waf_cookie_names=['acw_tc', 'cdn_sec_tc', 'acw_sc__v2'],
				use_proxy=False,
				persist_profile=True,
			),
			'agentrouter': ProviderConfig(
				name='agentrouter',
				domain='https://agentrouter.org',
				login_path='/login',
				# 该站没有独立签到接口：每日额度在账号登录成功的那一刻发放。
				# 仅查询用户信息不会触发签到，必须用邮箱密码主动走一次登录流程。
				# 登录接口受阿里云 WAF 保护，纯 HTTP 请求会被验证页拦截，因此
				# 这里不配置 login_api_path，改用真实浏览器完成登录。
				sign_in_path=None,  # 登录即完成签到，无需再调用签到接口
				user_info_path='/api/user/self',
				api_user_key='new-api-user',
				bypass_method='waf_cookies',
				waf_cookie_names=['acw_tc'],
				use_proxy=True,
				persist_profile=False,
			),
			'psyche': ProviderConfig(
				name='psyche',
				domain='https://welfare.0xpsyche.me',
				login_path='/login',
				sign_in_path='/api/user/checkin',
				user_info_path='/api/user/self',
				api_user_key='new-api-user',
				bypass_method=None,
				waf_cookie_names=None,
				use_proxy=False,
				persist_profile=False,
			),
			'apichatgpt': ProviderConfig(
				name='apichatgpt',
				domain='https://api.apichatgpt.top',
				login_path='/sign-in',
				login_api_path='/api/user/login',
				sign_in_path='/api/user/checkin',
				user_info_path='/api/user/self',
				api_user_key='New-Api-User',
				# The site normally authenticates with its session cookie.  If a
				# New-Api-User value is supplied it is still sent, but it is not
				# mandatory in the account secret.
				requires_api_user=False,
				bypass_method=None,
				waf_cookie_names=None,
				use_proxy=False,
				persist_profile=False,
			),
		}

		# 尝试从环境变量加载自定义 providers
		providers_str = os.getenv('PROVIDERS')
		if providers_str:
			try:
				providers_data = json.loads(providers_str)

				if not isinstance(providers_data, dict):
					print('[WARNING] PROVIDERS must be a JSON object, ignoring custom providers')
					return cls(providers=providers)

				# 解析自定义 providers,会覆盖默认配置
				for name, provider_data in providers_data.items():
					try:
						providers[name] = ProviderConfig.from_dict(
							name,
							provider_data,
							defaults=providers.get(name),
						)
					except Exception as e:
						print(f'[WARNING] Failed to parse provider "{name}": {e}, skipping')
						continue

				print(f'[INFO] Loaded {len(providers_data)} custom provider(s) from PROVIDERS environment variable')
			except json.JSONDecodeError as e:
				print(
					f'[WARNING] Failed to parse PROVIDERS environment variable: {e}, using default configuration only'
				)
			except Exception as e:
				print(f'[WARNING] Error loading PROVIDERS: {e}, using default configuration only')

		return cls(providers=providers)

	def get_provider(self, name: str) -> ProviderConfig | None:
		"""获取指定 provider 配置"""
		return self.providers.get(name)


@dataclass
class AccountConfig:
	"""账号配置"""

	cookies: dict | str | None
	api_user: str | None = None
	provider: str = 'anyrouter'
	name: str | None = None
	email: str | None = None
	password: str | None = None
	delay_seconds: int = 0
	access_token: str | None = None

	@classmethod
	def from_dict(cls, data: dict, index: int) -> 'AccountConfig':
		"""从字典创建 AccountConfig"""
		provider = data.get('provider', 'anyrouter')
		name = data.get('name', f'Account {index + 1}')
		login_identifier = data.get('username') or data.get('email')
		raw_access_token = data.get('access_token')
		access_token = (
			raw_access_token.strip() if isinstance(raw_access_token, str) and raw_access_token.strip() else None
		)

		return cls(
			cookies=data.get('cookies'),
			api_user=data.get('api_user'),
			provider=provider,
			name=name if name else None,
			email=login_identifier,
			password=data.get('password'),
			delay_seconds=_parse_delay_seconds(data.get('delay_seconds', 0)),
			access_token=access_token,
		)

	def has_access_token(self) -> bool:
		"""是否配置了个人访问令牌（Bearer access_token）"""
		return bool(self.access_token)

	def has_login_credentials(self) -> bool:
		"""是否配置了邮箱密码登录"""
		return bool(self.email and self.password)

	def get_display_name(self, index: int) -> str:
		"""获取显示名称"""
		return self.name if self.name else f'Account {index + 1}'


def _parse_accounts_config(
	accounts_str: str,
	env_name: str,
	default_provider: str,
	start_index: int,
) -> list[AccountConfig] | None:
	"""解析一个账号 Secret，并为该 Secret 设置默认 provider。"""
	try:
		accounts_data = json.loads(accounts_str)
	except json.JSONDecodeError as e:
		print(f'ERROR: {env_name} JSON 解析失败: {e}')
		print('HINT: 常见原因 - 末尾多余逗号、使用了单引号、包含注释、或换行格式问题')
		return None

	try:
		if isinstance(accounts_data, dict):
			accounts_data = [accounts_data]
		elif not isinstance(accounts_data, list):
			print(f'ERROR: {env_name} must use an account object or array format []')
			return None

		accounts = []
		for offset, account_dict in enumerate(accounts_data):
			i = start_index + offset
			if not isinstance(account_dict, dict):
				print(f'ERROR: {env_name} account {i + 1} configuration format is incorrect')
				return None
			account_dict = dict(account_dict)
			account_dict.setdefault('provider', default_provider)
			try:
				delay_seconds = _parse_delay_seconds(account_dict.get('delay_seconds', 0))
			except ValueError as exc:
				print(f'ERROR: {env_name} account {i + 1} delay_seconds is invalid: {exc}')
				return None
			account_dict['delay_seconds'] = delay_seconds
			configured_name = account_dict.get('name')
			if (
				default_provider == 'psyche'
				and isinstance(configured_name, str)
				and configured_name
				and not configured_name.strip('?')
			):
				account_dict['name'] = '无名公益站'

			raw_access_token = account_dict.get('access_token')
			if raw_access_token is not None and (not isinstance(raw_access_token, str) or not raw_access_token.strip()):
				print(f'ERROR: {env_name} account {i + 1} access_token must be a non-empty string')
				return None
			has_access_token = isinstance(raw_access_token, str) and bool(raw_access_token.strip())

			login_identifier = account_dict.get('username') or account_dict.get('email')
			api_user_optional = default_provider in {'apichatgpt', 'anyrouter'} or has_access_token
			if 'api_user' not in account_dict and not api_user_optional:
				has_login = login_identifier and account_dict.get('password')
				if not has_login:
					print(
						f'ERROR: {env_name} account {i + 1} missing required field (api_user) '
						'- only email+password login can omit it'
					)
					return None

			has_cookies = 'cookies' in account_dict and account_dict['cookies']
			has_login = login_identifier and account_dict.get('password')

			if not has_access_token and not has_cookies and not has_login:
				print(f'ERROR: {env_name} account {i + 1} must have access_token, cookies, or email+password')
				return None

			if 'name' in account_dict and not account_dict['name']:
				print(f'ERROR: {env_name} account {i + 1} name field cannot be empty')
				return None

			accounts.append(AccountConfig.from_dict(account_dict, i))

		return accounts
	except Exception as e:
		print(f'ERROR: {env_name} account configuration format is incorrect: {e}')
		return None


def _parse_delay_seconds(value: object) -> int:
	"""解析账号启动延迟，避免布尔值或小数被静默接受。"""
	if value is None or value == '':
		return 0
	if isinstance(value, bool):
		raise ValueError('must be a non-negative integer')
	if isinstance(value, int):
		delay_seconds = value
	elif isinstance(value, str) and value.strip().isdigit():
		delay_seconds = int(value.strip())
	else:
		raise ValueError('must be a non-negative integer')

	if delay_seconds < 0 or delay_seconds > 86_400:
		raise ValueError('must be between 0 and 86400')
	return delay_seconds


def load_accounts_config() -> list[AccountConfig] | None:
	"""从分站点环境变量加载账号配置，兼容原有 ANYROUTER_ACCOUNTS。"""
	account_sources = (
		('ANYROUTER_ACCOUNTS', 'anyrouter'),
		('AGENTROUTER_ACCOUNTS', 'agentrouter'),
		('PSYCHE_ACCOUNTS', 'psyche'),
		('APICHATGPT_ACCOUNTS', 'apichatgpt'),
	)
	accounts: list[AccountConfig] = []
	configured_sources = 0
	for env_name, default_provider in account_sources:
		accounts_str = os.getenv(env_name, '').strip()
		if not accounts_str:
			continue
		configured_sources += 1
		parsed_accounts = _parse_accounts_config(
			accounts_str,
			env_name,
			default_provider,
			len(accounts),
		)
		if parsed_accounts is None:
			return None
		accounts.extend(parsed_accounts)

	if not configured_sources:
		print(
			'ERROR: ANYROUTER_ACCOUNTS, AGENTROUTER_ACCOUNTS, PSYCHE_ACCOUNTS, or '
			'APICHATGPT_ACCOUNTS environment variable is required'
		)
		return None

	return accounts


def load_disabled_providers() -> set[str]:
	"""解析 DISABLED_PROVIDERS 环境变量，返回需要跳过签到的 provider 名称集合。

	支持三种写法：``apichatgpt``、``apichatgpt, psyche``（逗号或空格分隔）、
	``["apichatgpt"]``（JSON 数组）。返回值统一去除空白并转为小写；解析失败时
	只打印 [WARNING] 并返回空集合，绝不能因为开关写错就让整个签到崩溃。
	"""
	raw = os.getenv('DISABLED_PROVIDERS', '').strip()
	if not raw:
		return set()

	text = raw
	if text.startswith('['):
		try:
			decoded = json.loads(text)
		except json.JSONDecodeError as e:
			print(f'[WARNING] Failed to parse DISABLED_PROVIDERS as JSON array: {e}, ignoring switch')
			return set()

		if not isinstance(decoded, list):
			print('[WARNING] DISABLED_PROVIDERS must be a JSON array of provider names, ignoring switch')
			return set()

		names: list[str] = []
		for item in decoded:
			if isinstance(item, str):
				names.append(item)
			else:
				print(f'[WARNING] Ignoring non-string DISABLED_PROVIDERS entry: {item!r}')
		text = ','.join(names)
	elif '{' in text or '}' in text:
		print('[WARNING] DISABLED_PROVIDERS must be a comma/space separated list or a JSON array, ignoring switch')
		return set()

	return {token.strip().lower() for token in text.replace(',', ' ').split() if token.strip()}


def filter_disabled_providers(accounts: list[AccountConfig], disabled: set[str] | None) -> list[AccountConfig]:
	"""按 provider 过滤账号，保留未被禁用的账号，顺序保持不变。"""
	if not disabled:
		return accounts

	return [account for account in accounts if str(account.provider).strip().lower() not in disabled]


def select_accounts_for_target(
	accounts: list[AccountConfig],
	target: str | None = None,
) -> list[AccountConfig] | None:
	"""按 workflow 触发目标筛选账号。

	``all``（默认）保留旧行为；``non-apichatgpt`` 用于 Cloudflare 的
	常规站点触发；``apichatgpt-1`` / ``apichatgpt-2`` 等目标只运行
	APICHATGPT_ACCOUNTS 中对应序号的账号。序号按该 Secret 中的顺序计算，
	不会把账号密码复制到新的环境变量或日志中。
	"""
	raw_target = target if target is not None else os.getenv('CHECKIN_TARGET', 'all')
	normalized = str(raw_target).strip().lower().replace('_', '-')

	if normalized in {'', 'all', 'all-providers'}:
		return accounts

	if normalized in {'non-apichatgpt', 'non-api-chatgpt', 'general'}:
		return [account for account in accounts if account.provider != 'apichatgpt']

	prefixes = ('apichatgpt-', 'apichatgpt')
	index_text = None
	for prefix in prefixes:
		if normalized.startswith(prefix):
			index_text = normalized[len(prefix) :].lstrip('-')
			break

	if index_text and index_text.isdigit():
		account_number = int(index_text)
		if account_number < 1:
			print(f'ERROR: CHECKIN_TARGET account number must be >= 1: {raw_target}')
			return None

		api_accounts = [account for account in accounts if account.provider == 'apichatgpt']
		if account_number > len(api_accounts):
			print(
				f'ERROR: CHECKIN_TARGET requested APIChatGPT account {account_number}, '
				f'but only {len(api_accounts)} account(s) are configured'
			)
			return None
		return [api_accounts[account_number - 1]]

	print(f'ERROR: Unsupported CHECKIN_TARGET "{raw_target}". Use all, non-apichatgpt, or apichatgpt-N')
	return None
