from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from playwright.async_api import Page

from utils import browser


@pytest.mark.parametrize(
	('url', 'expected'),
	[
		('https://example.org/sign-in?redirect=/console', False),
		('https://example.org/login#next=/console', False),
		('https://console.example.org/sign-in', False),
		('https://example.org/console-old', False),
		('https://example.org/console/settings', True),
		('https://example.org/dashboard', True),
		('https://example.org/dashboard/', True),
	],
)
async def test_login_page_classification(url, expected):
	page = MagicMock(spec=Page, url=url)
	assert await browser.is_logged_in(page) is expected


@pytest.fixture
def submit_response(monkeypatch):
	# 表单操作与响应等待都留在本地，验证正常登录入口如何解释服务端结果。
	for name in ('_open_email_login_form', 'fill_email_credentials', 'submit_login_form'):
		monkeypatch.setattr(browser, name, AsyncMock())

	async def submit(payload):
		response = SimpleNamespace(status=200, json=AsyncMock(return_value=payload))
		pending = MagicMock()
		pending.__aenter__.return_value = SimpleNamespace(value=AsyncMock(return_value=response)())
		page = MagicMock(spec=Page)
		page.expect_response.return_value = pending
		return await browser.login_with_email_form(page, 'example', 'example', 1000)

	return submit


async def test_login_returns_only_user_from_new_session(submit_response):
	user = {'id': 42, 'username': 'example'}
	data = {'user': user, 'token_type': 'Bearer', 'access_token': 'fixture', 'session': {'sid': 'example'}}
	assert user == await submit_response({'success': True, 'data': data})


async def test_login_preserves_legacy_profile(submit_response):
	user = {'id': 42, 'checked_in': False}
	assert user == await submit_response({'success': True, 'data': user})


@pytest.mark.parametrize('flag', ['require_verification', 'require_2fa'])
async def test_login_reports_required_verification(submit_response, flag):
	with pytest.raises(RuntimeError, match='requires additional verification'):
		await submit_response({'success': True, 'data': {flag: True, 'flow_token': 'fixture'}})


async def test_login_rejects_incomplete_session(submit_response):
	with pytest.raises(RuntimeError, match='incomplete session'):
		await submit_response({'success': True, 'data': {'token_type': 'Bearer', 'user': {'id': 42}}})


async def test_rejected_password_preserves_server_error(submit_response):
	with pytest.raises(RuntimeError, match='Invalid credentials'):
		await submit_response({'success': False, 'message': 'Invalid credentials', 'data': {'id': 42}})
