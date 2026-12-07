import time

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from landing.models import ProjectConfig
from users.idle_session import SESSION_LAST_ACTIVITY_KEY
from users.models import Role, RoleAssignment

User = get_user_model()


@override_settings(IDLE_SESSION_TIMEOUT_SECONDS=300)
class IdleSessionMiddlewareTests(TestCase):
    def setUp(self):
        # The project-config cache is not rolled back with the test transaction.
        cache.delete('landing:project_config')
        self.user = User.objects.create_user(
            username='idleuser',
            email='idle@example.com',
            password='test-pass-123',
        )
        self.client = Client()
        self.client.force_login(self.user)

    def _save_config(self, **fields):
        cfg = ProjectConfig.get()
        for name, value in fields.items():
            setattr(cfg, name, value)
        cfg.save()

    def _expire_session(self, seconds_ago=120):
        session = self.client.session
        session[SESSION_LAST_ACTIVITY_KEY] = time.time() - seconds_ago
        session.save()

    def test_touch_updates_session_epoch(self):
        stale = time.time() - 10
        session = self.client.session
        session[SESSION_LAST_ACTIVITY_KEY] = stale
        session.save()

        response = self.client.post(reverse('users:session_touch'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'ok': True})

        session = self.client.session
        self.assertGreater(float(session[SESSION_LAST_ACTIVITY_KEY]), stale)

    @override_settings(IDLE_SESSION_TIMEOUT_SECONDS=60)
    def test_expired_session_logs_out_on_navigation(self):
        session = self.client.session
        session[SESSION_LAST_ACTIVITY_KEY] = time.time() - 120
        session.save()

        response = self.client.get('/', follow=False)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/')

    @override_settings(IDLE_SESSION_TIMEOUT_SECONDS=60)
    def test_expired_api_returns_401(self):
        session = self.client.session
        session[SESSION_LAST_ACTIVITY_KEY] = time.time() - 120
        session.save()

        response = self.client.post(
            reverse('users:session_touch'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(response.status_code, 401)
        data = response.json()
        self.assertEqual(data.get('error'), 'session_expired')
        self.assertEqual(data.get('redirect_url'), '/')

    @override_settings(IDLE_SESSION_TIMEOUT_SECONDS=3600)
    def test_project_config_timeout_overrides_setting(self):
        self._save_config(idle_logout_timeout_minutes=1)
        self._expire_session(120)

        response = self.client.get('/', follow=False)
        self.assertEqual(response.status_code, 302)

    def test_excluded_role_is_not_logged_out(self):
        role = Role.objects.create(name='NoIdleLogout')
        RoleAssignment.objects.create(user=self.user, role=role)
        self._save_config(idle_logout_excluded_roles=['NoIdleLogout'])
        self._expire_session(7200)

        response = self.client.get('/', follow=False)
        self.assertEqual(response.status_code, 200)