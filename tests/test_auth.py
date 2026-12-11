import asyncio
import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import utils.auth as auth


class FakeResponse:
	def __init__(self, status_code: int, payload: dict):
		self.status_code = status_code
		self._payload = payload

	def json(self):
		return self._payload


class FakeAsyncClient:
	def __init__(self, **kwargs):
		self.kwargs = kwargs
		self.cookies = {'session': 'synthetic-session'}
		self.post_calls = []
		self.get_calls = []

	async def __aenter__(self):
		return self

	async def __aexit__(self, *_args):
		return None

	async def post(self, url, **kwargs):
		self.post_calls.append((url, kwargs))
		return FakeResponse(200, {'success': True, 'data': {'id': 5155, 'username': 'synthetic'}})

	async def get(self, url, **kwargs):
		self.get_calls.append((url, kwargs))
		return FakeResponse(200, {'success': True, 'data': {'id': 5155, 'username': 'synthetic'}})


def test_api_credential_login_returns_session_and_user(monkeypatch):
	client = FakeAsyncClient()
	monkeypatch.setattr(auth.httpx, 'AsyncClient', lambda **kwargs: client)
	monkeypatch.setattr(auth, 'get_proxy_server', lambda use_proxy: None)

	result = asyncio.run(
		auth.login_with_api_credentials(
			'https://example.test',
			'/api/user/login',
			'/api/user/self',
			'synthetic-user',
			'synthetic-password',
			account_name='APIChatGPT',
		)
	)

	assert result is not None
	assert result.cookies == {'session': 'synthetic-session'}
	assert result.api_user == '5155'
	assert client.post_calls[0][0] == 'https://example.test/api/user/login'
	assert client.post_calls[0][1]['json'] == {'username': 'synthetic-user', 'password': 'synthetic-password'}
	assert client.get_calls[0][0] == 'https://example.test/api/user/self'


def test_api_credential_login_forwards_api_user_key(monkeypatch):
	client = FakeAsyncClient()
	monkeypatch.setattr(auth.httpx, 'AsyncClient', lambda **kwargs: client)
	monkeypatch.setattr(auth, 'get_proxy_server', lambda use_proxy: None)

	result = asyncio.run(
		auth.login_with_api_credentials(
			'https://example.test',
			'/api/user/login',
			'/api/user/self',
			'synthetic-user',
			'synthetic-password',
			account_name='AgentRouter',
			api_user_key='new-api-user',
		)
	)

	assert result is not None
	assert client.get_calls[0][1]['headers']['new-api-user'] == '5155'


def test_api_credential_login_seeds_waf_cookies(monkeypatch):
	client = FakeAsyncClient()
	monkeypatch.setattr(auth.httpx, 'AsyncClient', lambda **kwargs: client)
	monkeypatch.setattr(auth, 'get_proxy_server', lambda use_proxy: None)

	result = asyncio.run(
		auth.login_with_api_credentials(
			'https://example.test',
			'/api/user/login',
			'/api/user/self',
			'synthetic-user',
			'synthetic-password',
			account_name='AgentRouter',
			seed_cookies={'acw_tc': 'synthetic-acw'},
		)
	)

	assert result is not None
	assert client.cookies['acw_tc'] == 'synthetic-acw'
	assert result.cookies['acw_tc'] == 'synthetic-acw'


def test_api_credential_login_rejects_failed_response(monkeypatch):
	client = FakeAsyncClient()
	client.post = _failed_post
	monkeypatch.setattr(auth.httpx, 'AsyncClient', lambda **kwargs: client)
	monkeypatch.setattr(auth, 'get_proxy_server', lambda use_proxy: None)

	result = asyncio.run(
		auth.login_with_api_credentials(
			'https://example.test',
			'/api/user/login',
			'/api/user/self',
			'synthetic-user',
			'synthetic-password',
			account_name='APIChatGPT',
		)
	)

	assert result is None


async def _failed_post(_url, **_kwargs):
	return FakeResponse(401, {'success': False})


def test_api_credential_login_extracts_bearer_access_token_and_nested_user(monkeypatch):
	class BearerClient(FakeAsyncClient):
		def __init__(self, **kwargs):
			super().__init__(**kwargs)
			self.cookies = {}

		async def post(self, url, **kwargs):
			self.post_calls.append((url, kwargs))
			return FakeResponse(
				200,
				{
					'success': True,
					'data': {
						'access_token': 'jwt-access-token',
						'token_type': 'Bearer',
						'user': {'id': 79296, 'username': 'linuxdo_79296'},
					},
				},
			)

		async def get(self, url, **kwargs):
			self.get_calls.append((url, kwargs))
			return FakeResponse(200, {'success': True, 'data': {'id': 79296, 'username': 'linuxdo_79296'}})

	client = BearerClient()
	monkeypatch.setattr(auth.httpx, 'AsyncClient', lambda **kwargs: client)
	monkeypatch.setattr(auth, 'get_proxy_server', lambda use_proxy: None)

	result = asyncio.run(
		auth.login_with_api_credentials(
			'https://anyrouter.top',
			'/api/user/login',
			'/api/user/self',
			'user@example.com',
			'secret',
			account_name='AnyRouter',
		)
	)

	assert result is not None
	assert result.access_token == 'jwt-access-token'
	assert result.api_user == '79296'
	assert client.get_calls[0][1]['headers']['Authorization'] == 'Bearer jwt-access-token'


def test_refresh_access_token_exchanges_refresh_cookie():
	class SyncClient:
		def __init__(self, response):
			self.response = response
			self.calls = []

		def post(self, url, **kwargs):
			self.calls.append((url, kwargs))
			return self.response

	ok_resp = FakeResponse(
		200,
		{
			'success': True,
			'data': {
				'access_token': 'refreshed-jwt',
				'user': {'id': 79296},
			},
		},
	)
	ok_resp.text = '{"success":true}'
	client = SyncClient(ok_resp)

	res = auth.refresh_access_token(
		client,
		'https://anyrouter.top',
		{'Origin': 'https://anyrouter.top'},
		account_name='AnyRouter',
	)

	assert res == ('refreshed-jwt', '79296')
	assert client.calls[0][0] == 'https://anyrouter.top/api/user/auth/refresh'

	fail_resp = FakeResponse(401, {'success': False, 'code': 'AUTH_UNAUTHORIZED'})
	fail_resp.text = '{"success":false}'
	assert (
		auth.refresh_access_token(
			SyncClient(fail_resp),
			'https://anyrouter.top',
			{},
			account_name='AnyRouter',
		)
		is None
	)
