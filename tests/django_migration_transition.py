"""Check every project migration plus the public0.3 -> version0.4 transition.

Uses model/migration packages copied to a temporary directory and two fresh
SQLite databases. It never imports production settings or opens a live DB.
"""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

parser = argparse.ArgumentParser()
parser.add_argument('--source', type=Path, default=Path('/Users/daudakolo/Documents/bookflow-api'))
parser.add_argument('--overlay', type=Path, default=Path(__file__).resolve().parents[1])
parser.add_argument('--fresh-check-only', action='store_true')
arguments, unittest_arguments = parser.parse_known_args()
source = arguments.source.resolve()
overlay = arguments.overlay.resolve()
isolated = tempfile.TemporaryDirectory(prefix='bookflow-migration-transition-')
root = Path(isolated.name)

for app in ['account', 'books', 'notifications', 'vendor', 'blog']:
    package = root / app
    package.mkdir()
    for name in ['__init__.py', 'apps.py', 'models.py']:
        original = source / app / name
        if original.exists():
            shutil.copy2(original, package / name)
    shutil.copytree(source / app / 'migrations', package / 'migrations',
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    for updated in (overlay / app / 'migrations').glob('*.py'):
        shutil.copy2(updated, package / 'migrations' / updated.name)
    if (overlay / app / 'models.py').exists():
        shutil.copy2(overlay / app / 'models.py', package / 'models.py')
    for name in ['summary_models.py', 'push_models.py']:
        if (overlay / app / name).exists():
            shutil.copy2(overlay / app / name, package / name)
for name in ['managers.py', 'utils.py', 'authentication.py']:
    updated = overlay / 'account' / name
    shutil.copy2(updated if updated.exists() else source / 'account' / name, root / 'account' / name)
sys.path.insert(0, str(root))
# The real BooksConfig uses this flag to avoid starting its scheduler for migrations.
sys.argv = [sys.argv[0], 'migrate']

from django.conf import settings
settings.configure(
    SECRET_KEY='isolated-migration-test-only', USE_TZ=True,
    INSTALLED_APPS=[
        'django.contrib.admin', 'django.contrib.auth', 'django.contrib.contenttypes',
        'django.contrib.sessions', 'django.contrib.messages', 'django.contrib.staticfiles',
        'rest_framework.authtoken', 'rest_framework_simplejwt.token_blacklist',
        'account', 'books', 'notifications', 'vendor', 'blog', 'django_apscheduler',
    ],
    DATABASES={alias: {'ENGINE': 'django.db.backends.sqlite3', 'NAME': str(root / f'{alias}.sqlite3')}
               for alias in ['default', 'fresh']},
    AUTH_USER_MODEL='account.User', DEFAULT_AUTO_FIELD='django.db.models.BigAutoField',
    PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'],
    CLOUDINARY_STORAGE={'CLOUD_NAME': 'isolated-test', 'API_KEY': 'isolated', 'API_SECRET': 'isolated'},
)
import django
django.setup()
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.tokens import RefreshToken, AccessToken
from account.authentication import BookFlowJWTAuthentication
from account.models import User

if arguments.fresh_check_only:
    try:
        executor = MigrationExecutor(connections['default'])
        executor.migrate(executor.loader.graph.leaf_nodes())
        verified = MigrationExecutor(connections['default'])
        assert verified.migration_plan(verified.loader.graph.leaf_nodes()) == []
        print('Fresh isolated default database migrated to every graph leaf.')
    finally:
        connections.close_all()
        isolated.cleanup()
    raise SystemExit(0)


class MigrationTransitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.executor = MigrationExecutor(connections['default'])
        cls.leaves = cls.executor.loader.graph.leaf_nodes()
        cls.baseline = [
            ('account', '0011_user_apple_user_id_user_is_apple_signin') if app == 'account'
            else ('books', '0015_alter_videonotes_video_id') if app == 'books'
            else (app, name) for app, name in cls.leaves
        ]
        cls.executor.migrate(cls.baseline)
        historical = cls.executor.loader.project_state(cls.baseline).apps.get_model('account', 'User')
        cls.active_id = 'existing-public-active'
        cls.pending_id = 'existing-public-pending'
        active = historical.objects.create(id=cls.active_id, username='public-active', email='active@example.test', status='activated', password='local-test-value', is_active=True)
        pending = historical.objects.create(id=cls.pending_id, username='public-pending', email='pending@example.test', status='not activated', password='local-test-value', is_active=True)
        cls.legacy_active_access = str(AccessToken.for_user(active))
        cls.legacy_pending_access = str(AccessToken.for_user(pending))
        cls.executor = MigrationExecutor(connections['default'])
        cls.transition_plan = cls.executor.migration_plan(cls.leaves)
        cls.executor.migrate(cls.leaves)

    def test_complete_graph_has_no_conflicts_and_orders_new_account_migrations(self):
        loader = MigrationExecutor(connections['default']).loader
        loader.graph.validate_consistency()
        loader.graph.ensure_not_cyclic()
        self.assertEqual(loader.detect_conflicts(), {})
        self.assertIn(('account', '0015_supportmessage_user'), self.leaves)
        self.assertIn(('books', '0018_summarygeneration_summaryjob_summaryworkerheartbeat_and_more'), self.leaves)
        account_plan = [migration.name for migration, backwards in self.transition_plan if migration.app_label == 'account' and not backwards]
        self.assertEqual(account_plan, ['0012_user_google_user_id', '0013_otpservice_expiry_attempts', '0014_user_auth_version', '0015_supportmessage_user'])

    def test_fresh_database_applies_every_migration_leaf(self):
        # Some historical third-party data migrations use the default manager
        # instead of schema_editor.connection.alias. Give fresh migration its
        # own process/default DB rather than routing those operations elsewhere.
        result = subprocess.run([
            sys.executable, str(Path(__file__).resolve()), '--source', str(source),
            '--overlay', str(overlay), '--fresh-check-only',
        ], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_existing_activated_row_and_legacy_access_survive_transition(self):
        active = User.objects.get(id=self.active_id)
        self.assertEqual(active.auth_version, 0)
        self.assertEqual(active.email, 'active@example.test')
        self.assertEqual(str(BookFlowJWTAuthentication().get_user(AccessToken(self.legacy_active_access)).pk), self.active_id)
        pending = User.objects.get(id=self.pending_id)
        self.assertEqual(pending.status, 'not activated')
        self.assertEqual(pending.auth_version, 0)

    def test_later_activation_permanently_rejects_legacy_pending_token(self):
        pending = User.objects.get(id=self.pending_id)
        pending.status = 'activated'
        pending.auth_version += 1
        pending.save(update_fields=['status', 'auth_version'])
        with self.assertRaises(AuthenticationFailed):
            BookFlowJWTAuthentication().get_user(AccessToken(self.legacy_pending_access))
        new_refresh = RefreshToken.for_user(pending)
        new_refresh['auth_version'] = pending.auth_version
        self.assertEqual(str(BookFlowJWTAuthentication().get_user(new_refresh.access_token).pk), self.pending_id)


if __name__ == '__main__':
    try:
        unittest.main(argv=[sys.argv[0], *unittest_arguments], verbosity=2)
    finally:
        connections.close_all()
        isolated.cleanup()
