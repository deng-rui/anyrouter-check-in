"""通过 AnyRouter 官网页面完成密码登录和每日签到。"""

import hashlib
import os
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Response, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from utils.browser import load_browser_login_settings, password_login_profile, save_login_screenshot
from utils.config import ProviderConfig
from utils.proxy import get_playwright_proxy

CHECKIN_PATH = '/api/user/checkin'
CHECKIN_BUTTON = re.compile(
	r'^(立即签到|立即簽到|Check in now|今すぐチェックイン|Điểm danh ngay|Войдите сейчас|Se connecter maintenant)$',
	re.IGNORECASE,
)


def _response_for(url: str, method: str) -> Callable[[Response], bool]:
	# 只采信当前站点的响应。查询参数包含月份或验证信息，不参与路径匹配。
	return lambda response: response.url.partition('?')[0] == url and response.request.method == method


async def _success_data(response: Response) -> dict:
	path = urlsplit(response.url).path
	if not response.ok:
		raise RuntimeError(f'{path} 返回 HTTP {response.status}')
	try:
		payload = await response.json()
	except ValueError as exc:
		raise RuntimeError(f'{path} 未返回 JSON，请检查站点验证提示') from exc
	if not isinstance(payload, dict) or payload.get('success') is not True:
		message = payload.get('message') if isinstance(payload, dict) else None
		raise RuntimeError(f'{path} 请求失败：{message or "响应格式异常"}')
	data = payload.get('data')
	if not isinstance(data, dict):
		raise RuntimeError(f'{path} 缺少响应数据')
	return data


@asynccontextmanager
async def profile_session(
	provider: ProviderConfig, login: str, password: str, account_name: str
) -> AsyncIterator[Page]:
	# 显示名称可能重复或更改，使用登录名隔离普通浏览器的持久化目录。
	account_key = hashlib.sha256(login.encode()).hexdigest()
	settings = load_browser_login_settings(f'web-{account_key}', 'anyrouter', persist_profile=provider.persist_profile)
	origin = provider.domain.rstrip('/')
	async with async_playwright() as driver:
		channel = (
			'chromium'
			if Path(driver.chromium.executable_path).is_file()
			else ('msedge' if os.name == 'nt' else 'chrome')
		)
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
		except (PlaywrightError, RuntimeError, ValueError, TypeError):
			if page is not None:
				await save_login_screenshot(page, 'anyrouter', account_name, 'profile-error')
			raise
		finally:
			await context.close()


async def read_profile(page: Page, provider: ProviderConfig, login: str, expected_id: str | None) -> tuple[dict, bool]:
	origin = provider.domain.rstrip('/')
	# 页面可能并发请求余额和签到记录，导航前同时订阅，防止漏掉快速响应。
	async with (
		page.expect_response(_response_for(origin + CHECKIN_PATH, 'GET')) as calendar,
		page.expect_response(_response_for(origin + provider.user_info_path, 'GET')) as current_user,
	):
		await page.goto(origin + '/profile', wait_until='domcontentloaded')
		user = await _success_data(await current_user.value)
		user_id = user.get('id')
		if not user_id or (expected_id is not None and str(user_id) != expected_id):
			raise RuntimeError('个人资料中的账号 ID 不符')
		identifiers = {
			name.strip().casefold()
			for name in (user.get('username'), user.get('email'))
			if isinstance(name, str) and name.strip()
		}
		# 站点返回了登录名时，即使配置的 ID 与缓存一致，也须核对当前账号。
		if (identifiers or expected_id is None) and login.strip().casefold() not in identifiers:
			raise RuntimeError('个人资料与配置的登录账号不符')
	state = await _success_data(await calendar.value)
	stats = state.get('stats')
	if not isinstance(stats, dict) or not isinstance(stats.get('checked_in_today'), bool):
		raise RuntimeError('个人资料页未返回今日签到状态')
	return user, stats['checked_in_today']


async def click_checkin(page: Page, provider: ProviderConfig) -> None:
	origin = provider.domain.rstrip('/')
	async with page.expect_response(_response_for(origin + CHECKIN_PATH, 'POST')) as submitted:
		await page.get_by_role('button', name=CHECKIN_BUTTON).click()
	await _success_data(await submitted.value)
