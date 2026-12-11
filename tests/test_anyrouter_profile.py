import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import TypedDict
from urllib.parse import urlsplit

import pytest

from checkin import check_in_account
from utils import anyrouter_profile, config
from utils.config import AccountConfig, AppConfig


class SiteState(TypedDict):
	checked: bool | None
	login_challenge: bool
	self_status: int
	self_response: tuple[str, str] | None
	refresh_status: int
	refresh_token: str | None
	refresh_html: str | None
	refreshes: int
	record_submission: bool
	logins: int
	posts: int
	profile_loads: int
	reject_profile_reload: bool
	profile_ids: list[int]
	auth: list[str | None]
	error: str | None


LOGIN = """<form><input name="username"><input name="password" type="password">
<button type="submit">Login</button></form><script>
document.forms[0].onsubmit = async (e) => {
  e.preventDefault();
  const r = await fetch('/api/user/login', {method: 'POST', body: new URLSearchParams(new FormData(e.target))});
  const {data} = await r.json();
  if (!data?.access_token) return;
  location.assign('/dashboard');
};
</script>"""

PROFILE = """<button hidden>立即签到</button><script type="module">
const session = await (await fetch('/fixture/session')).json();
const headers = {Authorization: 'Bearer ' + session.access_token};
fetch('/api/user/self', {headers});
fetch('/api/user/checkin?month=2026-11', {headers}).then(r => r.json()).then(r => {
  if (!r.data) return;
  const button = document.querySelector('button');
  button.hidden = false;
  button.disabled = r.data.stats.checked_in_today;
  button.onclick = () => fetch('/api/user/checkin', {method: 'POST', headers});
});
</script>"""


@pytest.fixture
def local_site(monkeypatch):
	state: SiteState = {
		'checked': False,
		'login_challenge': False,
		'self_status': 200,
		'self_response': None,
		'refresh_status': 200,
		'refresh_token': 'fixture-access-token',
		'refresh_html': None,
		'refreshes': 0,
		'record_submission': True,
		'logins': 0,
		'posts': 0,
		'profile_loads': 0,
		'reject_profile_reload': False,
		'profile_ids': [42, 42],
		'auth': [],
		'error': None,
	}

	def unexpected_client(*args, **kwargs):
		raise AssertionError('Official AnyRouter account used the legacy flow')

	monkeypatch.setattr('checkin.login_with_credentials', unexpected_client)
	monkeypatch.setattr('checkin.get_waf_cookies_with_browser', unexpected_client)
	monkeypatch.setattr('checkin.run_check_in_requests', unexpected_client)

	class Site(BaseHTTPRequestHandler):
		def log_message(self, *args):
			pass

		def reply(self, content, status=200, headers=None, *, media_type=None):
			is_text = isinstance(content, str)
			body = (content if is_text else json.dumps(content)).encode()
			self.send_response(status)
			media_type = media_type or ('text/html' if is_text else 'application/json')
			self.send_header('Content-Type', media_type + '; charset=utf-8')
			self.send_header('Content-Length', str(len(body)))
			for name, value in (headers or {}).items():
				self.send_header(name, value)
			self.end_headers()
			self.wfile.write(body)

		def do_GET(self):
			path = urlsplit(self.path).path
			has_session = self.headers.get('Cookie') == 'fixture_session=active'
			if path in ('/login', '/sign-in'):
				if has_session:
					return self.reply('', 302, {'Location': '/dashboard'})
				return self.reply(LOGIN)
			if path == '/fixture/session':
				return self.reply({'access_token': 'fixture'}) if has_session else self.reply({}, 401)
			if path == '/dashboard':
				return self.reply('<main>Dashboard</main>')
			if path == '/profile':
				state['profile_loads'] += 1
				if state['reject_profile_reload'] and state['profile_loads'] > 1:
					return self.reply('', 302, {'Location': '/sign-in'})
				return self.reply(PROFILE)
			if path in ('/api/user/self', '/api/user/checkin'):
				if not self.authorized():
					return self.reply({'success': False}, 401)
				if path == '/api/user/self':
					if state['self_response'] is not None:
						media_type, body = state['self_response']
						return self.reply(body, state['self_status'], media_type=media_type)
					if state['self_status'] != 200:
						return self.reply({'success': False}, state['self_status'])
					user_id = state['profile_ids'].pop(0)
					return self.reply(
						{
							'success': True,
							'data': {
								'id': user_id,
								'email': 'sample@example.invalid' if user_id == 42 else 'other@example.invalid',
								'quota': 1000000 if state['checked'] else 500000,
								'used_quota': 0,
							},
						}
					)
				return self.reply({'success': True, 'data': {'stats': {'checked_in_today': state['checked']}}})
			self.reply({}, 404)

		def authorized(self):
			authorization = self.headers.get('Authorization')
			state['auth'].append(authorization)
			if authorization == 'Bearer fixture':
				return self.headers.get('Cookie') == 'fixture_session=active'
			return (
				authorization in {'Bearer fixture-user-token', 'Bearer fixture-access-token'}
				and self.headers.get('New-Api-User') == '42'
			)

		def do_POST(self):
			path = urlsplit(self.path).path
			if path == '/api/user/auth/refresh':
				state['refreshes'] += 1
				if self.headers.get('Cookie') != 'new_api_refresh=fixture-refresh':
					return self.reply({'success': False}, 401)
				if state['refresh_html'] is not None:
					return self.reply(state['refresh_html'], state['refresh_status'])
				if state['refresh_status'] != 200:
					return self.reply({'success': False}, state['refresh_status'])
				return self.reply({'success': True, 'data': {'access_token': state['refresh_token']}})
			if path == '/api/user/login':
				state['logins'] += 1
				body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
				if body != b'username=sample%40example.invalid&password=example':
					return self.reply({'success': False}, 401)
				if state['login_challenge']:
					return self.reply({'success': True, 'data': {'require_verification': True}})
				return self.reply(
					{
						'success': True,
						'data': {
							'user': {'id': 42},
							'token_type': 'Bearer',
							'access_token': 'fixture',
						},
					},
					headers={'Set-Cookie': 'fixture_session=active; Path=/; HttpOnly; SameSite=Strict; Max-Age=600'},
				)
			if path == '/api/user/checkin':
				state['posts'] += 1
				if not self.authorized():
					return self.reply({'success': False}, 401)
				if state['error']:
					return self.reply({'success': False, 'message': state['error']})
				state['checked'] = state['record_submission']
				return self.reply({'success': True, 'data': {'quota_awarded': 500000}})
			self.reply({}, 404)

	server = ThreadingHTTPServer(('127.0.0.1', 0), Site)
	thread = Thread(target=server.serve_forever, daemon=True)
	thread.start()
	origin = f'http://127.0.0.1:{server.server_port}'
	monkeypatch.setattr(config, 'ANYROUTER_ORIGIN', origin)
	monkeypatch.setenv('PROVIDERS', json.dumps({'anyrouter': {'domain': origin, 'persist_profile': False}}))
	monkeypatch.setenv('CHECKIN_WAIT_TIMEOUT_MS', '5000')
	monkeypatch.setenv('CHECKIN_HEADLESS', 'true')
	monkeypatch.setenv('DEBUG_MODE', 'false')
	try:
		yield state
	finally:
		server.shutdown()
		thread.join()
		server.server_close()


async def run_account(login='sample@example.invalid', api_user=None):
	account = AccountConfig(cookies=None, email=login, password='example', api_user=api_user, name='测试账号')
	return await check_in_account(account, 0, AppConfig.load_from_env())


async def test_checkin_uses_one_authenticated_web_session(local_site):
	local_site['reject_profile_reload'] = True
	success, before, after = await run_account()
	assert success
	assert (1.0, 2.0, '签到成功') == (before['quota'], after['quota'], after['check_in_status'])
	assert (1, 1) == (local_site['logins'], local_site['posts'])
	assert set(local_site['auth']) == {'Bearer fixture'}


async def run_bearer_account(cookies):
	account = AccountConfig.from_dict({'cookies': cookies, 'api_user': 42}, 0)
	return await check_in_account(account, 0, AppConfig.load_from_env())


@pytest.mark.parametrize('authorization', ['fixture-user-token', 'Bearer fixture-user-token'])
async def test_configured_authorization_is_used_as_a_bearer_header(local_site, authorization):
	success, before, after = await run_bearer_account({'authorization': authorization})
	assert success
	assert (1.0, 2.0, '签到成功') == (before['quota'], after['quota'], after['check_in_status'])
	assert (0, 1) == (local_site['logins'], local_site['posts'])
	assert {'Bearer fixture-user-token'} == set(local_site['auth'])


async def test_new_api_refresh_is_exchanged_before_profile_requests(local_site):
	account = AccountConfig.from_dict({'new_api_refresh': 'fixture-refresh', 'api_user': 42}, 0)
	success, before, after = await check_in_account(account, 0, AppConfig.load_from_env())
	assert success
	assert (1.0, 2.0, '签到成功') == (before['quota'], after['quota'], after['check_in_status'])
	assert {'Bearer fixture-access-token'} == set(local_site['auth'])
	assert 1 == local_site['posts']


@pytest.mark.parametrize(
	('checked', 'status', 'expected', 'label'),
	[(True, 200, '今日已签到', 'result'), (False, 200, '签到成功', 'result'), (False, 401, 'HTTP 401', 'error')],
)
async def test_debug_web_profile_saves_png(local_site, tmp_path, monkeypatch, checked, status, expected, label):
	monkeypatch.setenv('DEBUG_MODE', 'true')
	monkeypatch.setenv('CHECKIN_SCREENSHOT_DIR', str(tmp_path))
	local_site['checked'] = checked
	local_site['self_status'] = status
	success, _, detail = await run_account()
	assert success == (status == 200)
	assert expected in detail['check_in_status' if success else 'error']
	(image,) = tmp_path.glob(f'anyrouter_测试账号_*_profile-{label}.png')
	assert image.read_bytes().startswith(b'\x89PNG\r\n\x1a\n')


@pytest.mark.parametrize(
	('debug', 'status', 'private_text'),
	[
		(True, 200, ''),
		(True, 403, 'Cookie: fixture&#45;refresh'),
		(True, 200, 'access_token: fresh-secret'),
		(False, 200, ''),
	],
)
async def test_refresh_html_preview_is_offline_and_preserves_failure(
	local_site, tmp_path, monkeypatch, debug, status, private_text
):
	monkeypatch.setenv('DEBUG_MODE', str(debug))
	monkeypatch.setenv('CHECKIN_SCREENSHOT_DIR', str(tmp_path))
	local_site['refresh_status'] = status
	local_site['refresh_html'] = (
		'<h1>Verify this request</h1>'
		'<script>/* acw_sc__v2 */ document.querySelector("h1").remove()</script>'
		f'<img src="{config.ANYROUTER_ORIGIN}/profile"><p>{private_text}</p>'
	)
	save = anyrouter_profile.save_login_screenshot

	async def inspect_and_save(page, provider, name, label, **options):
		body = await page.locator('body').inner_text()
		assert ('已省略正文' if private_text else 'Verify this request') in body
		assert 'fixture-refresh' not in body and 'fresh-secret' not in body
		return await save(page, provider, name, label, **options)

	monkeypatch.setattr(anyrouter_profile, 'save_login_screenshot', inspect_and_save)
	account = AccountConfig.from_dict({'name': 'AN-R-1', 'new_api_refresh': 'fixture-refresh', 'api_user': 42}, 0)
	success, before, detail = await check_in_account(account, 0, AppConfig.load_from_env())
	assert not success and before is None
	assert '刷新访问令牌失败' in detail['error'] and f'HTTP {status}' in detail['error']
	assert (1, 0, 0) == (local_site['refreshes'], local_site['profile_loads'], local_site['posts'])
	images = list(tmp_path.glob('anyrouter_AN-R-1_*_api-html-static.png'))
	assert len(images) == int(debug)
	if debug:
		assert images[0].read_bytes().startswith(b'\x89PNG\r\n\x1a\n')


@pytest.mark.parametrize(
	('refresh_status', 'submit_error', 'expected', 'posts'),
	[
		(401, None, '刷新访问令牌失败：/api/user/auth/refresh 返回 HTTP 401', 0),
		(
			200,
			'fixture-refresh 和 fixture-access-token',
			'提交官网签到失败：/api/user/checkin 请求失败：[已隐藏] 和 [已隐藏]',
			1,
		),
	],
)
async def test_refresh_failures_report_stage_and_hide_tokens(
	local_site, capsys, refresh_status, submit_error, expected, posts
):
	local_site['refresh_status'] = refresh_status
	local_site['error'] = submit_error
	account = AccountConfig.from_dict({'new_api_refresh': ' fixture-refresh ', 'api_user': 42}, 0)
	success, _, detail = await check_in_account(account, 0, AppConfig.load_from_env())
	assert not success
	assert expected == detail['error']
	assert posts == local_site['posts']
	output = capsys.readouterr().out
	assert 'fixture-refresh' not in output and 'fixture-access-token' not in output


@pytest.mark.parametrize('token,expected', [('expired-token', 'HTTP 401'), ('fixture-user-token', '账号 ID')])
async def test_bearer_must_authenticate_the_configured_account(local_site, token, expected):
	local_site['profile_ids'] = [99]
	success, _, detail = await run_bearer_account({'authorization': token})
	assert not success and expected in detail['error']
	assert token not in detail['error']
	assert 0 == local_site['posts']


async def test_legacy_session_reports_how_to_update_configuration(local_site):
	success, _, detail = await run_bearer_account({'session': 'old-session'})
	assert not success and 'cookies.authorization' in detail['error']
	assert ([], 0) == (local_site['auth'], local_site['posts'])


async def test_bearer_account_already_checked_in_does_not_submit(local_site):
	local_site['checked'] = True
	success, before, after = await run_bearer_account({'authorization': 'fixture-user-token'})
	assert success and after['check_in_status'] == '今日已签到'
	assert before['quota'] == after['quota']
	assert 0 == local_site['posts']


async def test_already_checked_in_does_not_submit(local_site):
	local_site['checked'] = True
	success, before, after = await run_account()
	assert success and after['check_in_status'] == '今日已签到'
	assert before['quota'] == after['quota']
	assert 0 == local_site['posts']


@pytest.mark.parametrize('configured_id', [None, '99'])
async def test_mismatched_profile_cannot_check_in(local_site, configured_id):
	local_site['profile_ids'] = [99]
	success, _, detail = await run_account(api_user=configured_id)
	assert not success and '账号' in detail['error']
	assert 0 == local_site['posts']


async def test_additional_verification_stops_after_one_submission(local_site):
	local_site['error'] = 'Additional verification required'
	success, before, detail = await run_account()
	assert not success and before['quota'] == 1.0
	assert 'Additional verification required' in detail['error']
	assert 1 == local_site['posts']


async def test_password_challenge_prevents_profile_access(local_site, monkeypatch):
	local_site['login_challenge'] = True
	monkeypatch.setenv('CHECKIN_WAIT_TIMEOUT_MS', '3000')
	success, _, detail = await run_account()
	assert not success and 'requires additional verification' in detail['error']
	assert ([], 0) == (local_site['auth'], local_site['posts'])


async def test_unauthorized_profile_stops_before_submission(local_site):
	local_site['self_status'] = 401
	success, _, detail = await run_account()
	assert not success and 'HTTP 401' in detail['error']
	assert 0 == local_site['posts']


@pytest.mark.parametrize(
	('password_login', 'media_type', 'body', 'reason'),
	[
		(False, 'text/html', '<html><script>/* acw_sc__v2 body-only */</script></html>', '返回站点验证页'),
		(True, 'text/html', '<html><h1>Maintenance: body-only</h1></html>', '返回 HTML 页面'),
		(False, 'application/json', '{"body-only":', '未返回有效 JSON'),
	],
)
async def test_non_json_profile_reports_cause_without_submitting(local_site, password_login, media_type, body, reason):
	local_site['self_response'] = (media_type, body)
	if password_login:
		success, before, detail = await run_account()
		stage = '网页登录后'
	else:
		success, before, detail = await run_bearer_account({'authorization': 'fixture-user-token'})
		stage = '使用配置的令牌'
	assert not success and before is None
	assert stage in detail['error']
	assert f'/api/user/self {reason}（HTTP 200，{media_type}）' in detail['error']
	assert 'body-only' not in detail['error']
	assert (int(password_login), 0) == (local_site['logins'], local_site['posts'])


async def test_post_checkin_profile_must_be_same_user(local_site):
	local_site['profile_ids'] = [42, 99]
	success, before, detail = await run_account()
	assert not success and before['quota'] == 1.0
	assert '账号' in detail['error']
	assert 1 == local_site['posts']


async def test_unconfirmed_checkin_is_not_reported_as_success(local_site):
	local_site['record_submission'] = False
	success, _, detail = await run_account()
	assert not success and '未确认' in detail['error']
	assert 1 == local_site['posts']


async def test_missing_daily_state_prevents_submission(local_site):
	local_site['checked'] = None
	success, _, detail = await run_account()
	assert not success and '签到状态' in detail['error']
	assert 0 == local_site['posts']


async def test_persistent_login_is_reused_only_for_same_account(local_site, monkeypatch, tmp_path):
	monkeypatch.setenv('CHECKIN_BROWSER_PROFILE_DIR', str(tmp_path))
	monkeypatch.setenv(
		'PROVIDERS', json.dumps({'anyrouter': {'domain': config.ANYROUTER_ORIGIN, 'persist_profile': True}})
	)
	local_site['profile_ids'] = [42, 42, 42]
	assert (await run_account())[0]
	success, _, after = await run_account()
	assert success and after['check_in_status'] == '今日已签到'
	assert (1, 1) == (local_site['logins'], local_site['posts'])
	# 两个配置复用显示名称，第二个登录名仍须向站点独立认证。
	assert not (await run_account('other@example.invalid'))[0]
	assert (2, 1) == (local_site['logins'], local_site['posts'])


@pytest.mark.parametrize(
	'override',
	[
		{'domain': 'https://custom.example.org'},
		{'login_path': '/custom-login'},
		{'user_info_path': '/custom-self'},
		{'sign_in_path': None},
		{'sign_in_path': '/custom-checkin'},
		{'api_user_key': 'custom-user'},
	],
)
def test_custom_provider_options_keep_configured_api_flow(monkeypatch, override):
	monkeypatch.setenv('PROVIDERS', json.dumps({'anyrouter': {'domain': config.ANYROUTER_ORIGIN, **override}}))
	assert not AppConfig.load_from_env().providers['anyrouter'].uses_anyrouter_profile()
