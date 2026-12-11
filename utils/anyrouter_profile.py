"""处理 AnyRouter 新版个人资料与签到。"""

import hashlib
import html
import json
import os
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from playwright.async_api import (
	APIRequestContext,
	APIResponse,
	BrowserType,
	Page,
	ProxySettings,
	Response,
	async_playwright,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from utils.browser import load_browser_login_settings, password_login_profile, save_login_screenshot
from utils.config import ProviderConfig
from utils.debug import is_debug_enabled
from utils.proxy import get_playwright_proxy

CHECKIN_PATH = '/api/user/checkin'
CHECKIN_BUTTON = re.compile(
	r'^(立即签到|立即簽到|Check in now|今すぐチェックイン|Điểm danh ngay|Войдите сейчас|Se connecter maintenant)$',
	re.IGNORECASE,
)
BEARER_TOKEN = re.compile(r'(?:Bearer[ \t]+)?([A-Za-z0-9._~+/-]+=*)', re.IGNORECASE)


class ProfileHTMLResponseError(RuntimeError):
	"""保留本次 HTML 响应的正文，供请求会话关闭后生成静态预览。"""

	def __init__(self, message: str, body: bytes):
		super().__init__(message)
		self.body = body


def _chromium_channel(chromium: BrowserType) -> str:
	if Path(chromium.executable_path).is_file():
		return 'chromium'
	return 'msedge' if os.name == 'nt' else 'chrome'


def bearer_authorization(value: object) -> str:
	if not isinstance(value, str) or not (match := BEARER_TOKEN.fullmatch(value.strip(' \t'))):
		raise RuntimeError('请配置 cookies.authorization（裸令牌或 Bearer 令牌）')
	return f'Bearer {match[1]}'


def _response_for(url: str, method: str) -> Callable[[Response], bool]:
	# 只采信当前站点的响应。查询参数包含月份或验证信息，不参与路径匹配。
	return lambda response: response.url.partition('?')[0] == url and response.request.method == method


async def _success_data(response: Response | APIResponse) -> dict:
	path = urlsplit(response.url).path
	media_type = response.headers.get('content-type', '').partition(';')[0].strip().lower()
	if not response.ok:
		message = f'{path} 返回 HTTP {response.status}'
		if media_type == 'text/html' and is_debug_enabled():
			try:
				body = await response.body()
			except PlaywrightError:
				raise RuntimeError(message) from None
			raise ProfileHTMLResponseError(message, body)
		raise RuntimeError(message)
	body = await response.body()
	try:
		payload = json.loads(body)
	except ValueError as exc:
		detail = f'（HTTP {response.status}，{media_type or "未声明 Content-Type"}）'
		if media_type == 'text/html':
			# 普通维护页也可能返回 200。仅在 HTML 中有已知验证脚本标记时提示人工核验。
			if b'<script' in body.lower() and b'acw_sc__v2' in body:
				message = f'{path} 返回站点验证页{detail}，请在官网完成验证并核对今日签到状态'
			else:
				message = f'{path} 返回 HTML 页面{detail}'
			raise ProfileHTMLResponseError(message, body) from exc
		raise RuntimeError(f'{path} 未返回有效 JSON{detail}') from exc
	if not isinstance(payload, dict) or payload.get('success') is not True:
		message = payload.get('message') if isinstance(payload, dict) else None
		raise RuntimeError(f'{path} 请求失败：{message or "响应格式异常"}')
	data = payload.get('data')
	if not isinstance(data, dict):
		raise RuntimeError(f'{path} 缺少响应数据')
	return data


async def save_profile_html_preview(error: ProfileHTMLResponseError, account_name: str, secrets: list[str]) -> None:
	"""离线截取接口实际返回的静态 HTML，截图失败时保留原来的业务错误。"""
	if not is_debug_enabled():
		return
	try:
		markup = error.body.decode('utf-8', errors='replace')
		decoded = html.unescape(markup)
		# 刷新接口也可能把新令牌包在 HTML 里，此时调用方还不知道它的值。
		if any(secret in decoded for secret in secrets) or re.search(
			r'\b(?:access_token|refresh_token|new_api_refresh|authorization|bearer)\b', decoded, re.IGNORECASE
		):
			markup = '<p>响应可能含有认证信息，已省略正文。</p>'
		preview = (
			'<meta charset="utf-8"><p>API 响应静态预览 · 已禁用脚本和外部资源</p>'
			f'<p>{html.escape(str(error))}</p><hr>{markup}'
		)
		async with async_playwright() as driver:
			browser = await driver.chromium.launch(channel=_chromium_channel(driver.chromium))
			try:
				page = await browser.new_page(java_script_enabled=False, offline=True, service_workers='block')
				# 仅在内存中应答一次虚构地址，禁止原文中的脚本、跳转、表单和外部资源访问站点。
				preview_url = 'https://preview.invalid/'
				await page.route('**/*', lambda route: route.abort())
				await page.route(
					preview_url,
					lambda route: route.fulfill(
						headers={
							'Content-Type': 'text/html; charset=utf-8',
							'Content-Security-Policy': "sandbox; default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
						},
						body=preview,
					),
					times=1,
				)
				await page.goto(preview_url, wait_until='domcontentloaded', timeout=10_000)
				await save_login_screenshot(page, 'anyrouter', account_name, 'api-html-static', full_page=False)
			finally:
				await browser.close()
	except (PlaywrightError, OSError, ValueError) as exc:
		print(f'[WARN] {account_name}: 无法保存接口 HTML 静态预览（{type(exc).__name__}）')


@asynccontextmanager
async def profile_session(
	provider: ProviderConfig, login: str, password: str, account_name: str
) -> AsyncIterator[Page]:
	# 显示名称可能重复或更改，使用登录名隔离普通浏览器的持久化目录。
	account_key = hashlib.sha256(login.encode()).hexdigest()
	settings = load_browser_login_settings(f'web-{account_key}', 'anyrouter', persist_profile=provider.persist_profile)
	origin = provider.domain.rstrip('/')
	async with async_playwright() as driver:
		channel = _chromium_channel(driver.chromium)
		options: dict = {'channel': channel, 'headless': settings.headless}
		if proxy := get_playwright_proxy(use_proxy=provider.use_proxy):
			options['proxy'] = proxy
		try:
			context = await driver.chromium.launch_persistent_context(
				settings.profile_dir if settings.persist_profile else '', **options
			)
		except PlaywrightError as exc:
			raise RuntimeError(f'普通浏览器 {channel} 启动失败：{exc.message.splitlines()[0]}') from exc
		page = None
		try:
			context.set_default_timeout(settings.wait_timeout_ms)
			page = await context.new_page()
			await page.goto(origin + provider.login_path, wait_until='domcontentloaded')
			await page.wait_for_function(
				"""origin => {
					const section = location.pathname.split('/')[1];
					return location.origin === origin && (
						['dashboard', 'console'].includes(section) ||
						(['login', 'sign-in'].includes(section) && document.querySelector('form input[name="password"]'))
					);
				}""",
				arg=origin,
			)
			if urlsplit(page.url).path.rstrip('/') in ('/login', '/sign-in'):
				form = page.locator('form').filter(has=page.locator('input[name="password"]'))
				await form.locator('input[name="username"]').fill(login)
				await form.locator('input[name="password"]').fill(password)
				async with page.expect_response(_response_for(origin + '/api/user/login', 'POST')) as submitted:
					await form.locator('button[type="submit"]').click()
				response = await submitted.value
				if not response.ok:
					raise RuntimeError(f'密码登录返回 HTTP {response.status}')
				# 整页跳转会释放登录响应体。成功时直接用个人资料核验身份，无需取出会话令牌。
				try:
					await page.wait_for_url(re.compile(rf'^{re.escape(origin)}/(?:dashboard|console)(?:[/?#]|$)'))
				except PlaywrightTimeoutError:
					await password_login_profile(response)
					raise RuntimeError('登录后未进入控制台，请检查站点验证提示') from None
			yield page
			await save_login_screenshot(page, 'anyrouter', account_name, 'profile-result')
		except (PlaywrightError, RuntimeError, ValueError, TypeError):
			if page is not None:
				await save_login_screenshot(page, 'anyrouter', account_name, 'profile-error')
			raise
		finally:
			await context.close()


def _verify_user(user: dict, expected_id: str | None, login: str | None = None) -> None:
	user_id = user.get('id')
	if not user_id or (expected_id is not None and str(user_id) != expected_id):
		raise RuntimeError('个人资料中的账号 ID 不符')
	if login is None:
		return
	identifiers = {
		name.strip().casefold()
		for name in (user.get('username'), user.get('email'))
		if isinstance(name, str) and name.strip()
	}
	# 站点返回了登录名时，即使配置的 ID 与缓存一致，也须核对当前账号。
	if (identifiers or expected_id is None) and login.strip().casefold() not in identifiers:
		raise RuntimeError('个人资料与配置的登录账号不符')


async def _read_checkin_state(response: Response | APIResponse) -> bool:
	state = await _success_data(response)
	stats = state.get('stats')
	if not isinstance(stats, dict) or not isinstance(stats.get('checked_in_today'), bool):
		raise RuntimeError('未返回今日签到状态')
	return bool(stats['checked_in_today'])


async def read_profile(page: Page, provider: ProviderConfig, login: str, expected_id: str | None) -> tuple[dict, bool]:
	origin = provider.domain.rstrip('/')
	# 页面可能并发请求余额和签到记录，导航前同时订阅，防止漏掉快速响应。
	async with (
		page.expect_response(_response_for(origin + CHECKIN_PATH, 'GET')) as calendar,
		page.expect_response(_response_for(origin + provider.user_info_path, 'GET')) as current_user,
	):
		await page.goto(origin + '/profile', wait_until='domcontentloaded')
		user = await _success_data(await current_user.value)
		_verify_user(user, expected_id, login)
	return user, await _read_checkin_state(await calendar.value)


async def click_checkin(page: Page, provider: ProviderConfig) -> dict[str, str]:
	origin = provider.domain.rstrip('/')
	async with page.expect_response(_response_for(origin + CHECKIN_PATH, 'POST')) as submitted:
		await page.get_by_role('button', name=CHECKIN_BUTTON).click()
	response = await submitted.value
	await _success_data(response)
	# 复用刚才的同源认证读取余额和记录，避免重新导航打断页面刷新或登录状态。
	headers = {}
	for name in ('Authorization', provider.api_user_key):
		if value := await response.request.header_value(name):
			headers[name] = value
	return headers


@asynccontextmanager
async def profile_request_session(
	provider: ProviderConfig, refresh_cookie: str | None = None
) -> AsyncIterator[APIRequestContext]:
	proxy = cast(ProxySettings | None, get_playwright_proxy(use_proxy=provider.use_proxy))
	async with async_playwright() as driver:
		options: dict = {'proxy': proxy}
		if refresh_cookie:
			origin = provider.domain.rstrip('/')
			host = urlsplit(origin).hostname
			if not host:
				raise RuntimeError('Provider domain 缺少有效主机名')
			options['storage_state'] = {
				'cookies': [
					{
						'name': 'new_api_refresh',
						'value': refresh_cookie.strip(),
						'domain': host,
						'path': '/api/user/auth',
						# storage_state 要求完整的 Cookie 属性；-1 表示仅在当前会话有效。
						'expires': -1,
						'httpOnly': True,
						'secure': origin.startswith('https://'),
						'sameSite': 'Strict',
					}
				],
				'origins': [],
			}
		request = await driver.request.new_context(**options)
		try:
			yield request
		finally:
			await request.dispose()


async def refresh_profile_token(request: APIRequestContext, provider: ProviderConfig) -> str:
	"""用会话刷新 Cookie 获取短期 Bearer 访问令牌。"""
	origin = provider.domain.rstrip('/')
	response = await request.post(
		origin + '/api/user/auth/refresh',
		headers={'Accept': 'application/json', 'Origin': origin, 'Referer': origin + '/'},
		max_redirects=0,
	)
	data = await _success_data(response)
	access_token = data.get('access_token')
	if not isinstance(access_token, str) or not access_token.strip():
		raise RuntimeError('/api/user/auth/refresh 缺少 access_token')
	return bearer_authorization(access_token)


async def request_profile(
	request: APIRequestContext, provider: ProviderConfig, headers: dict[str, str], expected_id: str
) -> tuple[dict, bool]:
	origin = provider.domain.rstrip('/')
	user = await _success_data(await request.get(origin + provider.user_info_path, headers=headers, max_redirects=0))
	_verify_user(user, expected_id)
	state = await request.get(origin + CHECKIN_PATH, headers=headers, max_redirects=0)
	return user, await _read_checkin_state(state)


async def submit_profile_checkin(request: APIRequestContext, provider: ProviderConfig, headers: dict[str, str]) -> None:
	response = await request.post(provider.domain.rstrip('/') + CHECKIN_PATH, headers=headers, max_redirects=0)
	await _success_data(response)
